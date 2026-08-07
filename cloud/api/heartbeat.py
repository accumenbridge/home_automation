"""Hub heartbeat monitoring: noticing that a house has gone quiet.

THE RULE THIS FILE EXISTS FOR
-----------------------------
**Miss two check-ins and the customer is told that monitoring is down.**

It is the cloud half of the rule ``hub/veyviz_agent/assurance.py`` implements on
the other side of the wire, and the reason both halves exist is that neither can
do the job alone. The hub watches the house and says so every few minutes; but a
hub that has crashed, lost its power supply or had its broadband replaced by a
well-meaning nephew cannot report its own death -- no software on a dead machine
can. The only signal that catches that failure is the *absence* of the beats,
and the only place that absence can be observed is somewhere else. Here.

A safety promise that fails silently is worse than one never made, because it
displaces the phone call that would otherwise have happened. And a monitoring
system that has gone quiet looks exactly like a monitoring system with nothing to
report: a calm dashboard, no alerts, and an elderly parent who has been lying on
a bathroom floor since Tuesday. So silence is not the absence of an alert here.
Silence *is* the alert.

WHY TWO, AND WHY THE COUNT IS OF INTERVALS
------------------------------------------
One missed check-in is a lost packet, a router rebooting for a firmware update,
a two-minute ISP blip. Alerting on it teaches a customer to ignore the alert,
which costs more than the alert is worth. Two consecutive misses is ten minutes
of silence at the default 300-second cadence, which no ordinary hiccup produces.
The threshold is counted in whole intervals of the *hub's own declared cadence*
(``hubs.heartbeat_interval_s``), so a site on a five-minute cadence and a site on
an hourly one are both judged against what they promised rather than against a
constant somebody picked here.

There is no grace fudge factor on top. Two whole missed intervals already
contains all the slack a jittery flush schedule needs, and a fudge factor is a
number nobody can defend when it is the reason a customer was told late.

LIVENESS IS RECEPTION TIME, NEVER PAYLOAD TIME
----------------------------------------------
``hub_monitoring.last_checkin_at`` is when the cloud *received* something, not
when the house says it happened. This matters precisely in the case the ingest
path is built for: a hub that has been offline all day reconnects and floods its
backlog, and every envelope in it is stamped this morning. That hub is alive
*now*. Dating its liveness from the payload would leave it looking dead until the
backlog drained, and would raise a monitoring-down alert about a house that is
talking to us at that very moment.

Any traffic counts as proof of life -- a report, a visit log, a telemetry sample.
``last_heartbeat_at`` separately records the real assurance beat, because "the
hub is reachable" and "the assurance module is still beating" are different
facts and a support engineer needs both.

WHAT HAPPENS WHEN IT COMES BACK
-------------------------------
The alert is resolved and *the same people who were told it was down are told it
is back*. Anything less leaves a customer believing their house is unwatched,
which is the same silence the alert existed to break, pointed the other way.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, Final, List, Optional, Tuple
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from cloud import db as db_module
from cloud.api import alerts as alerts_module
from cloud.api.alerts import Delivery, Notifier
from cloud.api.auth import Capability, Principal, requires, tenant_db
from cloud.api.ingest import HubRequest, hub_request

_LOG = logging.getLogger("veyviz.cloud.heartbeat")

__all__ = [
    "CheckIn",
    "MONITORING_DOWN_KIND",
    "MONITORING_DOWN_SEVERITY",
    "MISSED_CHECKINS_BEFORE_ALERT",
    "MonitoringState",
    "SweepResult",
    "record_hub_report",
    "monitoring_states",
    "record_checkin",
    "router",
    "sweep",
    "sweep_every_tenant",
]

#: Two. See the module docstring: it is the product promise, not a tuning knob.
MISSED_CHECKINS_BEFORE_ALERT: Final[int] = 2

#: The alert kind and its dedupe key. One per hub, live at a time -- a house that
#: has been down for a week produces one alert, not two thousand.
MONITORING_DOWN_KIND: Final[str] = "monitoring.down"

#: A hub whose clock differs from ours by more than this is logged loudly. It is
#: not a reason to refuse the check-in -- the hub is plainly alive -- but every
#: event it sends carries an ``occurred_at`` from that clock, so a house whose
#: history is five hours out is a support call waiting to happen.
MAX_ACCEPTABLE_CLOCK_SKEW_S: Final[int] = 300

#: ``critical`` is the cloud's own tier: not something wrong *in* the house, but
#: the service that watches the house having stopped working. It outranks
#: ``safety`` so that an escalation step configured for safety alerts is included.
MONITORING_DOWN_SEVERITY: Final[str] = "critical"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(moment: datetime) -> datetime:
    """Treat a naive timestamp as UTC rather than as local time.

    Everything in the database is ``timestamptz``; a naive datetime arriving from
    a caller is a bug in the caller, but interpreting it as the *server's* local
    zone would turn that bug into an off-by-five-and-a-half-hours alert, which is
    much harder to see than the bug itself.
    """
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


# ------------------------------------------------------------------- records


@dataclass(frozen=True)
class CheckIn:
    """The result of hearing from a hub."""

    hub_id: UUID
    at: datetime
    heartbeats: int
    #: True when this check-in ended a monitoring-down state. The deliveries
    #: below are then the "it is back" messages.
    recovered: bool = False
    deliveries: List[Delivery] = field(default_factory=list)


@dataclass(frozen=True)
class MonitoringState:
    """One hub, as the console's fleet page reads it."""

    hub_id: UUID
    name: str
    serial: str
    heartbeat_interval_s: int
    last_checkin_at: Optional[datetime]
    last_heartbeat_at: Optional[datetime]
    missed_checkins: int
    monitoring_down: bool
    down_since: Optional[datetime]
    alert_id: Optional[UUID]
    #: The hub's own last report about itself. See the column comments in the
    #: migration: recorded, never trusted as liveness.
    last_queue_depth: Optional[int] = None
    hub_reported_live: Optional[bool] = None


@dataclass(frozen=True)
class SweepResult:
    """What one pass over one tenant's fleet found."""

    swept: int
    went_down: Tuple[UUID, ...] = ()
    still_down: Tuple[UUID, ...] = ()
    deliveries: Tuple[Delivery, ...] = ()

    @property
    def down(self) -> int:
        return len(self.went_down) + len(self.still_down)


# --------------------------------------------------------------- check-ins


def record_checkin(
    session: Session,
    *,
    hub_id: UUID,
    at: Optional[datetime] = None,
    heartbeats: int = 0,
    notifier: Optional[Notifier] = None,
) -> CheckIn:
    """Record that we have heard from this hub, and recover it if it was down.

    Args:
        hub_id: the hub. Must be in this session's tenant -- a foreign id is
            invisible to the policy and raises :class:`~cloud.api.alerts.UnknownHub`.
        at: reception time. Defaults to now. Never the payload's timestamp; see
            the module docstring.
        heartbeats: how many *assurance beats* this call represents. Ingest
            passes the number of accepted (non-duplicate) beats in the batch, so
            a hub re-sending a batch whose acknowledgement was lost does not
            inflate the count. Zero means "other traffic": still proof of life.
        notifier: gateway for the "monitoring is back" message.

    Returns:
        A :class:`CheckIn`. ``recovered`` is True exactly when this call ended a
        monitoring-down state, and ``deliveries`` are the messages that went to
        the people who had been told it was down.
    """
    moment = _aware(at or _utcnow())

    # Read the previous state under a row lock before the upsert: recovery is a
    # transition, and a plain UPSERT ... RETURNING would hand back the new values
    # with the old ones already gone. The lock keeps two concurrent batches from
    # both deciding they were the one that recovered the hub, which would send
    # the customer two "it is back" messages.
    previous = session.execute(
        text(
            "SELECT monitoring_down, down_alert_id FROM hub_monitoring "
            "WHERE hub_id = :hub_id FOR UPDATE"
        ),
        {"hub_id": hub_id},
    ).first()

    updated = session.execute(
        text(
            """
            INSERT INTO hub_monitoring
                (hub_id, tenant_id, last_checkin_at, last_heartbeat_at, checkins,
                 missed_checkins, monitoring_down, down_since, down_alert_id,
                 created_at, updated_at)
            SELECT h.id, h.tenant_id, :at,
                   CASE WHEN :heartbeats > 0 THEN :at END,
                   :heartbeats, 0, false, NULL, NULL, :at, :at
              FROM hubs h
             WHERE h.id = :hub_id
            ON CONFLICT (hub_id) DO UPDATE SET
                last_checkin_at = GREATEST(
                    coalesce(hub_monitoring.last_checkin_at, EXCLUDED.last_checkin_at),
                    EXCLUDED.last_checkin_at),
                last_heartbeat_at = GREATEST(
                    hub_monitoring.last_heartbeat_at, EXCLUDED.last_heartbeat_at),
                checkins = hub_monitoring.checkins + EXCLUDED.checkins,
                missed_checkins = 0,
                monitoring_down = false,
                down_since = NULL,
                down_alert_id = NULL,
                updated_at = EXCLUDED.updated_at
            RETURNING hub_id
            """
        ),
        {"hub_id": hub_id, "at": moment, "heartbeats": max(0, int(heartbeats))},
    ).first()
    if updated is None:
        # The SELECT found no hub: either there is no such hub, or it belongs to
        # another integrator and the policy refuses to admit it exists.
        raise alerts_module.UnknownHub(f"no hub {hub_id} in this tenant")

    # A hub that is talking to us has been seen, whatever else it said.
    session.execute(
        text(
            "UPDATE hubs SET last_seen_at = GREATEST(coalesce(last_seen_at, :at), :at), "
            "updated_at = :at WHERE id = :hub_id"
        ),
        {"at": moment, "hub_id": hub_id},
    )

    if previous is None or not previous.monitoring_down:
        return CheckIn(hub_id=hub_id, at=moment, heartbeats=max(0, int(heartbeats)))

    deliveries: List[Delivery] = []
    if previous.down_alert_id is not None:
        deliveries = alerts_module.resolve_alert(
            session,
            previous.down_alert_id,
            resolution=(
                "Monitoring is back. Veyviz is hearing from this hub again and "
                "alerts from the house will reach you as normal."
            ),
            now=moment,
            notifier=notifier,
            tell_the_people_we_told=True,
        )
    _LOG.info("hub %s checked in and monitoring is live again", hub_id)
    return CheckIn(
        hub_id=hub_id,
        at=moment,
        heartbeats=max(0, int(heartbeats)),
        recovered=True,
        deliveries=deliveries,
    )


def record_hub_report(
    session: Session,
    *,
    hub_id: UUID,
    queue_depth: Optional[int] = None,
    monitoring_live: Optional[bool] = None,
) -> None:
    """Keep what the hub said about itself alongside what we observed.

    Kept separately from ``last_checkin_at`` and never mixed into it. The whole
    point of this subsystem is that a hub's own opinion is not evidence of its
    liveness -- but it is the first thing support asks for once liveness is
    established, because "reachable with a 40,000-envelope backlog" and
    "reachable but no longer watching the house" are different faults with the
    same symptom.
    """
    if queue_depth is None and monitoring_live is None:
        return
    session.execute(
        text(
            "UPDATE hub_monitoring SET "
            "last_queue_depth = coalesce(:queue_depth, last_queue_depth), "
            "hub_reported_live = coalesce(:live, hub_reported_live) "
            "WHERE hub_id = :hub_id"
        ),
        {"queue_depth": queue_depth, "live": monitoring_live, "hub_id": hub_id},
    )


# ----------------------------------------------------------------- the sweep


def sweep(
    session: Session,
    *,
    now: Optional[datetime] = None,
    notifier: Optional[Notifier] = None,
) -> SweepResult:
    """Look at every active hub in this tenant and raise what needs raising.

    Idempotent, and that is the property that makes it safe to run every minute:
    the alert's dedupe key means a hub that has been silent for a week produces
    one alert on the sweep that first noticed and nothing on the ten thousand
    after it. ``missed_checkins`` is recomputed each pass rather than incremented,
    so a sweep that did not run for an hour reports the truth rather than a count
    of how often the sweeper ran.

    A hub that has *never* checked in is measured from its enrolment. That is
    deliberate: an install that was commissioned and never phoned home is exactly
    the silent failure this function exists to find, and treating "no check-in
    yet" as healthy would hide the worst case of all.

    The sweep also dispatches whatever notifications are due, so a deployment
    that runs only this job still delivers the escalation chain on time.
    """
    at = _aware(now or _utcnow())
    rows = session.execute(
        text(
            """
            SELECT h.id AS hub_id, h.name, h.serial, h.heartbeat_interval_s,
                   coalesce(m.last_checkin_at, h.last_seen_at, h.enrolled_at,
                            h.created_at) AS reference,
                   m.last_checkin_at,
                   coalesce(m.monitoring_down, false) AS monitoring_down,
                   m.down_alert_id,
                   (m.hub_id IS NOT NULL) AS tracked
              FROM hubs h
              LEFT JOIN hub_monitoring m ON m.hub_id = h.id
             WHERE h.is_active
             ORDER BY h.created_at
            """
        )
    ).all()

    went_down: List[UUID] = []
    still_down: List[UUID] = []

    for row in rows:
        interval = max(1, int(row.heartbeat_interval_s))
        silence_s = (at - _aware(row.reference)).total_seconds()
        missed = max(0, int(silence_s // interval))
        overdue = missed >= MISSED_CHECKINS_BEFORE_ALERT

        if not row.tracked:
            session.execute(
                text(
                    "INSERT INTO hub_monitoring (hub_id, tenant_id, created_at, updated_at) "
                    "SELECT h.id, h.tenant_id, :at, :at FROM hubs h WHERE h.id = :hub_id "
                    "ON CONFLICT (hub_id) DO NOTHING"
                ),
                {"hub_id": row.hub_id, "at": at},
            )

        session.execute(
            text(
                "UPDATE hub_monitoring SET missed_checkins = :missed, "
                "last_swept_at = :at, updated_at = :at WHERE hub_id = :hub_id"
            ),
            {"missed": missed, "at": at, "hub_id": row.hub_id},
        )

        if not overdue:
            continue
        if row.monitoring_down:
            still_down.append(row.hub_id)
            continue

        alert = alerts_module.open_alert(
            session,
            hub_id=row.hub_id,
            kind=MONITORING_DOWN_KIND,
            severity=MONITORING_DOWN_SEVERITY,
            summary=_monitoring_down_summary(
                name=str(row.name),
                last_checkin_at=row.last_checkin_at,
                missed=missed,
            ),
            detail={
                "hub_serial": str(row.serial),
                "hub_name": str(row.name),
                "missed_checkins": missed,
                "heartbeat_interval_s": interval,
                "last_checkin_at": (
                    row.last_checkin_at.isoformat() if row.last_checkin_at else None
                ),
                "silent_for_s": int(silence_s),
            },
            dedupe_key=MONITORING_DOWN_KIND,
            now=at,
        )
        session.execute(
            text(
                "UPDATE hub_monitoring SET monitoring_down = true, down_since = :at, "
                "down_alert_id = :alert_id, updated_at = :at WHERE hub_id = :hub_id"
            ),
            {"at": at, "alert_id": alert.id, "hub_id": row.hub_id},
        )
        went_down.append(row.hub_id)
        _LOG.warning(
            "hub %s (%s) has missed %d check-ins; monitoring is down and the "
            "customer is being told",
            row.hub_id,
            row.serial,
            missed,
        )

    deliveries = alerts_module.dispatch_due(session, now=at, notifier=notifier)
    return SweepResult(
        swept=len(rows),
        went_down=tuple(went_down),
        still_down=tuple(still_down),
        deliveries=tuple(deliveries),
    )


def _monitoring_down_summary(
    *, name: str, last_checkin_at: Optional[datetime], missed: int
) -> str:
    """The sentence the customer actually reads.

    It says three things on purpose: that we have stopped hearing from the hub,
    when we last did, and -- the part that is easy to leave out and is the whole
    reason for the alert -- that alerts from the house will not reach them until
    it is fixed. A message that only said "hub offline" would be read as an
    infrastructure detail rather than as the end of the promise they paid for.
    """
    since = (
        f"since {last_checkin_at.isoformat(timespec='seconds')}"
        if last_checkin_at is not None
        else "at all since it was installed"
    )
    return (
        f"Monitoring is down for {name}: Veyviz has not heard from this hub "
        f"{since} ({missed} missed check-ins). Alerts from this house will not "
        f"reach you until it is back online."
    )


def sweep_every_tenant(
    *,
    now: Optional[datetime] = None,
    notifier: Optional[Notifier] = None,
) -> Dict[UUID, SweepResult]:
    """Run :func:`sweep` once per active tenant. **A scheduled job, not a handler.**

    Enumerating tenants is the one thing this file does that cannot be done from
    inside a tenant context -- by definition it is asking a question about all of
    them -- so it reads the tenant list through the platform connection, in one
    statement that selects nothing but ids, and then does every piece of real
    work inside an ordinary per-tenant session where the policies apply as usual.

    No request handler calls this. It is invoked by the fleet cron, and it is
    written to be greppable for exactly that reason.
    """
    with db_module.platform_connection() as connection:
        tenant_ids = [
            row[0]
            for row in connection.execute(
                text("SELECT id FROM tenants WHERE is_active ORDER BY created_at")
            )
        ]

    results: Dict[UUID, SweepResult] = {}
    for tenant_id in tenant_ids:
        # One transaction per tenant: a failure sweeping one integrator's fleet
        # must not roll back the alerts already raised for another's.
        try:
            with db_module.tenant_session(tenant_id) as session:
                results[tenant_id] = sweep(session, now=now, notifier=notifier)
        except Exception:  # pragma: no cover - one tenant must not stop the fleet
            _LOG.exception("heartbeat sweep failed for tenant %s", tenant_id)
    return results


# ------------------------------------------------------------------ reading


def monitoring_states(session: Session) -> List[MonitoringState]:
    """Every active hub in this tenant and whether we are hearing from it."""
    rows = session.execute(
        text(
            """
            SELECT h.id AS hub_id, h.name, h.serial, h.heartbeat_interval_s,
                   m.last_checkin_at, m.last_heartbeat_at,
                   coalesce(m.missed_checkins, 0) AS missed_checkins,
                   coalesce(m.monitoring_down, false) AS monitoring_down,
                   m.down_since, m.down_alert_id, m.last_queue_depth,
                   m.hub_reported_live
              FROM hubs h
              LEFT JOIN hub_monitoring m ON m.hub_id = h.id
             WHERE h.is_active
             ORDER BY h.name
            """
        )
    ).all()
    return [
        MonitoringState(
            hub_id=row.hub_id,
            name=str(row.name),
            serial=str(row.serial),
            heartbeat_interval_s=int(row.heartbeat_interval_s),
            last_checkin_at=row.last_checkin_at,
            last_heartbeat_at=row.last_heartbeat_at,
            missed_checkins=int(row.missed_checkins),
            monitoring_down=bool(row.monitoring_down),
            down_since=row.down_since,
            alert_id=row.down_alert_id,
            last_queue_depth=row.last_queue_depth,
            hub_reported_live=row.hub_reported_live,
        )
        for row in rows
    ]


# ------------------------------------------------------------------- the API


class HeartbeatIn(BaseModel):
    """What a hub says when it checks in. All of it optional but the fact of it.

    Nothing here is required, because the *arrival* is the message. A hub with a
    corrupted config that can still make an HTTPS request is a hub that is alive,
    and refusing its check-in over a missing field would raise a
    monitoring-down alert about a house that is talking to us.
    """

    agent_version: Optional[str] = None
    firmware_version: Optional[str] = None
    queue_depth: Optional[int] = None
    #: The hub's own opinion of whether *it* can still see its sensors, from
    #: ``assurance.monitoring_live``. Recorded, never trusted as liveness: a hub
    #: that says "I am fine" is only telling us it is running.
    monitoring_live: Optional[bool] = None
    #: The hub's own clock. Compared against reception time and logged when the
    #: two disagree badly; never used as the check-in time.
    at: Optional[datetime] = None


class HeartbeatAck(BaseModel):
    """The response. Informational, and deliberately inert.

    ``hub/veyviz_agent/cloud.py`` has no receive side at all -- it checks the
    status code and discards the body -- so nothing here can be a command even if
    a future version of this file tried to make one. This is what a human with
    curl sees.
    """

    received_at: datetime
    heartbeat_interval_s: int
    #: When we will consider this hub to have missed enough check-ins to tell the
    #: customer. Publishing it makes the promise auditable from outside.
    monitoring_down_after: datetime
    recovered: bool = False


class MonitoringOut(BaseModel):
    """One hub's monitoring state, for the app and the console."""

    hub_id: UUID
    name: str
    serial: str
    heartbeat_interval_s: int
    last_checkin_at: Optional[datetime] = None
    last_heartbeat_at: Optional[datetime] = None
    missed_checkins: int = 0
    monitoring_down: bool = False
    down_since: Optional[datetime] = None
    alert_id: Optional[UUID] = None
    last_queue_depth: Optional[int] = None
    hub_reported_live: Optional[bool] = None


router = APIRouter(prefix="/v1", tags=["heartbeat"])


@router.post("/heartbeat", response_model=HeartbeatAck)
def post_heartbeat(
    body: Optional[HeartbeatIn] = None,
    context: HubRequest = Depends(hub_request),
) -> HeartbeatAck:
    """A hub says it is alive.

    Separate from ``/v1/ingest`` because it has to work when ingest cannot: a hub
    whose queue is enormous, or whose last batch was rejected, is still a hub
    that must be able to say "I am here" in one small request. The check-in is
    recorded from the server's clock, not from ``body.at``, for the reason given
    in the module docstring -- ``at`` is kept only as a diagnostic of clock skew.
    """
    identity, session = context.identity, context.session
    now = _utcnow()
    if body is not None and (body.agent_version or body.firmware_version):
        session.execute(
            text(
                "UPDATE hubs SET agent_version = coalesce(:agent, agent_version), "
                "firmware_version = coalesce(:firmware, firmware_version), "
                "updated_at = :now WHERE id = :hub_id"
            ),
            {
                "agent": body.agent_version,
                "firmware": body.firmware_version,
                "now": now,
                "hub_id": identity.hub_id,
            },
        )
    checkin = record_checkin(
        session, hub_id=identity.hub_id, at=now, heartbeats=1
    )
    if body is not None:
        record_hub_report(
            session,
            hub_id=identity.hub_id,
            queue_depth=body.queue_depth,
            monitoring_live=body.monitoring_live,
        )
        if body.at is not None:
            skew = abs((now - _aware(body.at)).total_seconds())
            if skew > MAX_ACCEPTABLE_CLOCK_SKEW_S:
                _LOG.warning(
                    "hub %s reports a clock %.0fs away from ours; every event it "
                    "sends will be dated by that clock",
                    identity.hub_id,
                    skew,
                )
    interval = identity.heartbeat_interval_s
    return HeartbeatAck(
        received_at=checkin.at,
        heartbeat_interval_s=interval,
        monitoring_down_after=checkin.at
        + timedelta(seconds=interval * MISSED_CHECKINS_BEFORE_ALERT),
        recovered=checkin.recovered,
    )


@router.get("/monitoring", response_model=List[MonitoringOut])
def read_monitoring(
    principal: Principal = Depends(requires(Capability.READ_TENANT)),
    session: Session = Depends(tenant_db),
) -> List[MonitoringOut]:
    """Is Veyviz hearing from my hubs?

    The screen a customer opens when they want to know whether the thing they
    bought is working. It answers from the cloud's own reception record rather
    than from anything the hub claims about itself, because the case that matters
    is the one where the hub cannot claim anything.
    """
    return [MonitoringOut(**vars(state)) for state in monitoring_states(session)]
