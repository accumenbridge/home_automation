"""Fleet OTA: staged, per tenant, and reversible.

WHAT AN OTA IS ALLOWED TO BE, HERE
----------------------------------
An *offer of an artifact*. A version string, a storage reference and a digest.
That is the whole vocabulary, and it is the whole vocabulary on purpose: the
moment this file could send a hub something that named an entity or a state, the
cloud would be on the control path and rule 1 would be over. There is no column
in ``080_fleet_backup_billing_tunnels.sql`` that can hold such a value and no
field in :class:`OfferOut` that could carry one; ``test_a_fleet_offer_can_only_
name_an_artifact`` enumerates the fields so a later addition fails the suite.

WHY THE HUB PULLS
-----------------
``hub/veyviz_agent/cloud.py`` has no receive side at all -- it POSTs a batch,
reads the status code and discards the body. So an OTA cannot be pushed, and
nothing here tries: the hub's updater calls ``GET /v1/fleet/offer`` on its own
schedule with its own credential, and the connection is outbound like every
other one a house makes. There is no inbound path to a house in this file, and a
house that never asks is never updated -- which is the correct failure mode,
because the alternative is a service that can reach into a home.

The hub also decides whether to take the offer. The cloud publishes; the house
consents. That is why the result comes back as a *report* rather than being
assumed from the fact that an offer was made.

WHY STAGED, AND WHAT A STAGE ACTUALLY GATES
-------------------------------------------
A rollout that could go everywhere at once can brick an integrator's entire book
of business in four minutes, and the remedy for that is one truck per house. So a
release walks a ladder -- three houses, then thirty, then the fleet -- and each
rung has two gates:

* **A failure budget.** Counted in whole hubs rather than as a ratio, because a
  ratio on a three-house canary rounds to "one failure is 33%, and 33% is under
  the 50% threshold".
* **A soak time**, measured from the moment the previous stage closed. Most
  firmware faults that matter appear on the second boot or after eight hours of
  uptime, so a canary that succeeded ninety seconds ago has proved nothing about
  the night. :func:`advance_rollout` refuses to open the next stage early rather
  than warning about it.

Exceeding the budget does not merely stop the ladder: it *pauses the rollout*, so
no further hub is offered the image even if a stage was already open. The next
call an operator makes is :func:`roll_back`.

ROLLBACK IS A FACT, NOT AN INFERENCE
------------------------------------
``rollout_targets.from_release_id`` is recorded when a hub is enrolled, before
anything is offered. Putting a fleet back is then a matter of offering each hub
the artifact it came from, which the database already knows. A hub whose previous
version has no release row -- it shipped from the factory that way -- cannot be
rolled back to an image nobody has, and :func:`roll_back` says so by name instead
of quietly offering an artifact that does not exist.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Final, List, Optional, Sequence, Tuple
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from cloud.api.auth import Capability, Principal, requires, tenant_db
from cloud.api.ingest import HubRequest, hub_request

_LOG = logging.getLogger("veyviz.cloud.fleet")

__all__ = [
    "ARTIFACT_KINDS",
    "MAX_INSTALL_ATTEMPTS",
    "Offer",
    "RollbackResult",
    "RolloutError",
    "RolloutView",
    "StageGate",
    "StagePlan",
    "StageView",
    "TargetView",
    "UnknownRelease",
    "UnknownRollout",
    "advance_rollout",
    "list_releases",
    "list_rollouts",
    "offers_for_hub",
    "plan_rollout",
    "publish_release",
    "record_result",
    "roll_back",
    "rollout_view",
    "router",
    "start_rollout",
]

#: What a release can be an image of. A hub image and a device firmware travel
#: the same ladder and are installed by different machinery in the house.
ARTIFACT_KINDS: Final[Tuple[str, ...]] = ("device-firmware", "hub-image")

#: How many times one hub may fail an install before it is given up on. Three,
#: because the first failure is often a truncated download and the second is
#: often the same ISP; a fourth attempt is a hub with a real problem and
#: retrying it forever hides that behind a number that never stops climbing.
MAX_INSTALL_ATTEMPTS: Final[int] = 3

#: Target states that are still in flight. A stage is not finished while any of
#: its targets is one of these.
IN_FLIGHT: Final[Tuple[str, ...]] = ("pending", "offered", "installing")

#: What a hub may report about itself.
REPORTABLE_STATES: Final[Tuple[str, ...]] = ("installing", "succeeded", "failed")


class RolloutError(RuntimeError):
    """A rollout was asked to do something its current state does not allow."""


class UnknownRelease(LookupError):
    """No release with that id in this tenant -- including somebody else's."""


class UnknownRollout(LookupError):
    """No rollout with that id in this tenant."""


def _utcnow() -> datetime:
    """The real instant. The cloud is the real world's clock; see cloud/db.py."""
    return datetime.now(timezone.utc)


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------- records


@dataclass(frozen=True)
class Offer:
    """One artifact a hub is being offered. **Nothing else fits in here.**

    No entity, no channel, no state, no schedule. A hub that received a field it
    did not recognise would be a hub that could be told something, and this
    dataclass is the shape of what "told" is allowed to mean.
    """

    rollout_id: UUID
    #: ``install`` or ``rollback``. The hub treats them identically -- fetch,
    #: verify the digest, apply -- and the distinction exists so that the report
    #: which comes back can be attributed to the right half of a campaign.
    action: str
    artifact_kind: str
    component: str
    version: str
    storage_ref: str
    sha256: str
    byte_size: Optional[int] = None


@dataclass(frozen=True)
class StagePlan:
    """One rung, as an operator describes it before the rollout exists."""

    name: str
    hub_ids: Tuple[UUID, ...]
    min_soak_s: int = 0
    max_failures: int = 0


@dataclass(frozen=True)
class TargetView:
    """One hub's place in a rollout."""

    id: UUID
    hub_id: UUID
    hub_serial: str
    stage_position: int
    state: str
    attempts: int
    from_version: Optional[str]
    can_roll_back: bool
    last_error: Optional[str] = None
    completed_at: Optional[datetime] = None


@dataclass(frozen=True)
class StageView:
    """One rung, as the console reads it."""

    id: UUID
    position: int
    name: str
    status: str
    min_soak_s: int
    max_failures: int
    opened_at: Optional[datetime]
    closed_at: Optional[datetime]
    targets: Tuple[TargetView, ...] = ()

    @property
    def failures(self) -> int:
        return sum(1 for target in self.targets if target.state == "failed")

    @property
    def in_flight(self) -> int:
        return sum(1 for target in self.targets if target.state in IN_FLIGHT)


@dataclass(frozen=True)
class RolloutView:
    """A whole campaign: the release, the ladder, and every hub on it."""

    id: UUID
    name: str
    status: str
    release_id: UUID
    component: str
    version: str
    halted_reason: Optional[str]
    started_at: Optional[datetime]
    completed_at: Optional[datetime]
    rolled_back_at: Optional[datetime]
    stages: Tuple[StageView, ...] = ()

    @property
    def targets(self) -> Tuple[TargetView, ...]:
        return tuple(
            target for stage in self.stages for target in stage.targets
        )


@dataclass(frozen=True)
class StageGate:
    """What one call to :func:`advance_rollout` decided, and why.

    ``action`` is one of ``opened``, ``waiting``, ``soaking``, ``completed``,
    ``halted`` or ``idle``. The reason is carried as prose because this is the
    line an operator reads at 6am when a rollout has not moved, and "waiting"
    with no explanation is the same as no answer at all.
    """

    rollout_id: UUID
    action: str
    reason: str
    stage_id: Optional[UUID] = None
    stage_position: Optional[int] = None
    stage_name: Optional[str] = None
    #: When ``action`` is ``soaking``: the instant the next stage may open.
    ready_at: Optional[datetime] = None


@dataclass(frozen=True)
class RollbackResult:
    """What a rollback could and could not undo."""

    rollout_id: UUID
    rolled_back: int
    skipped: int
    #: Hubs whose previous version has no release row, so there is no artifact to
    #: put back. Named rather than counted: somebody has to visit them.
    unrecoverable: Tuple[UUID, ...] = ()


# ------------------------------------------------------------------- releases


def publish_release(
    session: Session,
    *,
    component: str,
    version: str,
    storage_ref: str,
    sha256: str,
    artifact_kind: str = "device-firmware",
    byte_size: Optional[int] = None,
    notes: Optional[str] = None,
    now: Optional[datetime] = None,
) -> UUID:
    """Record an artifact this integrator has published. Returns its id.

    The bytes are in the integrator's own storage and never pass through this
    service; ``storage_ref`` is a key in that storage and the schema refuses an
    inline ``data:`` reference. ``sha256`` is what the hub checks before it
    flashes itself, so an artifact with no digest is not publishable here at all.

    Re-publishing the same ``(kind, component, version)`` updates the reference
    and the digest rather than creating a second row: a rebuild that changed the
    binary under a version number that did not change is a mistake worth making
    visible, and one row per version is what makes it visible.
    """
    if artifact_kind not in ARTIFACT_KINDS:
        raise ValueError(
            f"unknown artifact kind {artifact_kind!r}; expected one of {ARTIFACT_KINDS}"
        )
    at = _aware(now or _utcnow())
    row = session.execute(
        text(
            """
            INSERT INTO firmware_releases
                (tenant_id, artifact_kind, component, version, storage_ref,
                 sha256, byte_size, notes, published_at, created_at, updated_at)
            VALUES
                (veyviz_current_tenant(), :artifact_kind, :component, :version,
                 :storage_ref, :sha256, :byte_size, :notes, :at, :at, :at)
            ON CONFLICT ON CONSTRAINT firmware_releases_version_key DO UPDATE SET
                storage_ref = EXCLUDED.storage_ref,
                sha256 = EXCLUDED.sha256,
                byte_size = EXCLUDED.byte_size,
                notes = EXCLUDED.notes,
                updated_at = EXCLUDED.updated_at
            RETURNING id
            """
        ),
        {
            "artifact_kind": artifact_kind,
            "component": component,
            "version": version,
            "storage_ref": storage_ref,
            "sha256": sha256.lower(),
            "byte_size": byte_size,
            "notes": notes,
            "at": at,
        },
    ).one()
    return row.id


def list_releases(session: Session, *, limit: int = 200) -> List[Dict[str, Any]]:
    """This tenant's releases, newest first. No tenant predicate; see the policy."""
    rows = session.execute(
        text(
            "SELECT id, artifact_kind, component, version, storage_ref, sha256, "
            "byte_size, notes, published_at, is_active FROM firmware_releases "
            "ORDER BY published_at DESC, component LIMIT :limit"
        ),
        {"limit": limit},
    ).all()
    return [dict(row._mapping) for row in rows]


# ------------------------------------------------------------------- planning


def plan_rollout(
    session: Session,
    *,
    name: str,
    release_id: UUID,
    stages: Sequence[StagePlan],
    created_by: Optional[UUID] = None,
    now: Optional[datetime] = None,
) -> UUID:
    """Build a rollout and enrol its hubs, stage by stage. Nothing is offered yet.

    Enrolment is where the rollback story is written down: for every hub, the
    version it is on right now is recorded on the target row, together with the
    release row that version corresponds to when one exists. Doing it here rather
    than at rollback time is the whole point -- by the time somebody needs to roll
    back, the hub is running the new image and cannot be asked what it used to
    have.

    Raises:
        UnknownRelease: the release is not in this tenant, including when it is in
            somebody else's -- the row is simply not visible.
        RolloutError: a stage with no hubs, or a hub named twice, or a hub that is
            not in this tenant. All three are refused before anything is written,
            because a half-built ladder is worse than none.
    """
    at = _aware(now or _utcnow())
    release = session.execute(
        text(
            "SELECT id, artifact_kind, component, version FROM firmware_releases "
            "WHERE id = :id AND is_active"
        ),
        {"id": release_id},
    ).first()
    if release is None:
        raise UnknownRelease(f"no active release {release_id} in this tenant")
    if not stages:
        raise RolloutError("a rollout needs at least one stage")

    seen: Dict[UUID, int] = {}
    for position, stage in enumerate(stages, start=1):
        if not stage.hub_ids:
            raise RolloutError(f"stage {position} ({stage.name!r}) has no hubs")
        for hub_id in stage.hub_ids:
            if hub_id in seen:
                raise RolloutError(
                    f"hub {hub_id} is in stage {seen[hub_id]} and stage {position}; "
                    "a hub cannot be in a rollout twice"
                )
            seen[hub_id] = position

    known = {
        row.id
        for row in session.execute(
            text("SELECT id FROM hubs WHERE id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": [str(hub_id) for hub_id in seen]},
        ).all()
    }
    missing = sorted(str(hub_id) for hub_id in seen if hub_id not in known)
    if missing:
        raise RolloutError(f"not hubs in this tenant: {', '.join(missing)}")

    rollout_id: UUID = session.execute(
        text(
            """
            INSERT INTO rollouts
                (tenant_id, release_id, name, status, created_by, created_at,
                 updated_at)
            VALUES
                (veyviz_current_tenant(), :release_id, :name, 'planned',
                 :created_by, :at, :at)
            RETURNING id
            """
        ),
        {"release_id": release_id, "name": name, "created_by": created_by, "at": at},
    ).one().id

    for position, stage in enumerate(stages, start=1):
        stage_id: UUID = session.execute(
            text(
                """
                INSERT INTO rollout_stages
                    (tenant_id, rollout_id, position, name, min_soak_s,
                     max_failures, status, created_at)
                VALUES
                    (veyviz_current_tenant(), :rollout_id, :position, :name,
                     :min_soak_s, :max_failures, 'pending', :at)
                RETURNING id
                """
            ),
            {
                "rollout_id": rollout_id,
                "position": position,
                "name": stage.name,
                "min_soak_s": max(0, int(stage.min_soak_s)),
                "max_failures": max(0, int(stage.max_failures)),
                "at": at,
            },
        ).one().id

        # One statement per stage rather than per hub. The `from_release_id`
        # lookup is a LEFT JOIN against the release catalogue on the hub's
        # current version string, so a hub running something we never published
        # gets a NULL there and is reported as unrecoverable by `roll_back`
        # rather than being offered an artifact that does not exist.
        session.execute(
            text(
                """
                INSERT INTO rollout_targets
                    (tenant_id, rollout_id, stage_id, hub_id, release_id,
                     from_release_id, from_version, state, created_at, updated_at)
                SELECT veyviz_current_tenant(), :rollout_id, :stage_id, h.id,
                       :release_id, prev.id, h.firmware_version, 'pending', :at, :at
                  FROM hubs h
                  LEFT JOIN firmware_releases prev
                         ON prev.artifact_kind = :artifact_kind
                        AND prev.component = :component
                        AND prev.version = h.firmware_version
                 WHERE h.id = ANY(CAST(:hub_ids AS uuid[]))
                """
            ),
            {
                "rollout_id": rollout_id,
                "stage_id": stage_id,
                "release_id": release_id,
                "artifact_kind": release.artifact_kind,
                "component": release.component,
                "hub_ids": [str(hub_id) for hub_id in stage.hub_ids],
                "at": at,
            },
        )

    _LOG.info(
        "planned rollout %s of %s %s across %d stage(s) and %d hub(s)",
        name,
        release.component,
        release.version,
        len(stages),
        len(seen),
    )
    return rollout_id


# ------------------------------------------------------------------ the ladder


def start_rollout(
    session: Session, rollout_id: UUID, *, now: Optional[datetime] = None
) -> StageGate:
    """Move a planned rollout to ``in_progress`` and open its first stage."""
    at = _aware(now or _utcnow())
    row = session.execute(
        text("SELECT id, status FROM rollouts WHERE id = :id FOR UPDATE"),
        {"id": rollout_id},
    ).first()
    if row is None:
        raise UnknownRollout(f"no rollout {rollout_id} in this tenant")
    if row.status != "planned":
        raise RolloutError(
            f"rollout {rollout_id} is {row.status}; only a planned rollout starts"
        )
    session.execute(
        text(
            "UPDATE rollouts SET status = 'in_progress', started_at = :at, "
            "updated_at = :at WHERE id = :id"
        ),
        {"at": at, "id": rollout_id},
    )
    return advance_rollout(session, rollout_id, now=at)


def advance_rollout(
    session: Session, rollout_id: UUID, *, now: Optional[datetime] = None
) -> StageGate:
    """Open, hold or close the ladder. Idempotent, and safe to run every minute.

    The order of the checks is the safety property:

    1. A rollout that is not ``in_progress`` does nothing. A paused or
       rolled-back campaign cannot be nudged back into life by a cron job.
    2. An open stage with anything still in flight *waits*. It does not open the
       next rung "because most of them worked".
    3. An open stage over its failure budget **halts the whole rollout**, not
       merely the stage. Every remaining hub stops being offered the image in the
       same transaction that noticed, which is the difference between three bad
       installs and three hundred.
    4. A closed stage's soak time is a refusal, not a warning.
    """
    at = _aware(now or _utcnow())
    rollout = session.execute(
        text(
            "SELECT id, status, halted_reason FROM rollouts WHERE id = :id FOR UPDATE"
        ),
        {"id": rollout_id},
    ).first()
    if rollout is None:
        raise UnknownRollout(f"no rollout {rollout_id} in this tenant")
    if rollout.status != "in_progress":
        return StageGate(
            rollout_id=rollout_id,
            action="idle",
            reason=f"rollout is {rollout.status}",
        )

    stages = session.execute(
        text(
            """
            SELECT s.id, s.position, s.name, s.status, s.min_soak_s,
                   s.max_failures, s.opened_at, s.closed_at,
                   count(t.id) FILTER (WHERE t.state = ANY(CAST(:in_flight AS text[])))
                       AS in_flight,
                   count(t.id) FILTER (WHERE t.state = 'failed') AS failed,
                   count(t.id) AS total
              FROM rollout_stages s
              LEFT JOIN rollout_targets t ON t.stage_id = s.id
             WHERE s.rollout_id = :rollout_id
             GROUP BY s.id, s.position, s.name, s.status, s.min_soak_s,
                      s.max_failures, s.opened_at, s.closed_at
             ORDER BY s.position
            """
        ),
        {"rollout_id": rollout_id, "in_flight": list(IN_FLIGHT)},
    ).all()

    open_stage = next((stage for stage in stages if stage.status == "open"), None)
    if open_stage is not None:
        if int(open_stage.failed) > int(open_stage.max_failures):
            return _halt(session, rollout_id, open_stage, at)
        if int(open_stage.in_flight) > 0:
            return StageGate(
                rollout_id=rollout_id,
                action="waiting",
                reason=(
                    f"stage {open_stage.position} ({open_stage.name}) has "
                    f"{open_stage.in_flight} of {open_stage.total} hub(s) still to "
                    "report"
                ),
                stage_id=open_stage.id,
                stage_position=int(open_stage.position),
                stage_name=str(open_stage.name),
            )
        session.execute(
            text(
                "UPDATE rollout_stages SET status = 'closed', closed_at = :at "
                "WHERE id = :id"
            ),
            {"at": at, "id": open_stage.id},
        )
        closed_at = at
        closed_position = int(open_stage.position)
    else:
        closed = [stage for stage in stages if stage.status == "closed"]
        closed_at = _aware(closed[-1].closed_at) if closed and closed[-1].closed_at else at
        closed_position = int(closed[-1].position) if closed else 0

    nxt = next(
        (stage for stage in stages if stage.status == "pending"), None
    )
    if nxt is None:
        session.execute(
            text(
                "UPDATE rollouts SET status = 'completed', completed_at = :at, "
                "updated_at = :at WHERE id = :id"
            ),
            {"at": at, "id": rollout_id},
        )
        return StageGate(
            rollout_id=rollout_id,
            action="completed",
            reason=f"every stage closed; {closed_position} stage(s) installed",
        )

    ready_at = closed_at + timedelta(seconds=int(nxt.min_soak_s))
    if closed_position > 0 and at < ready_at:
        return StageGate(
            rollout_id=rollout_id,
            action="soaking",
            reason=(
                f"stage {nxt.position} ({nxt.name}) opens after {nxt.min_soak_s}s of "
                f"soak on stage {closed_position}"
            ),
            stage_id=nxt.id,
            stage_position=int(nxt.position),
            stage_name=str(nxt.name),
            ready_at=ready_at,
        )

    session.execute(
        text(
            "UPDATE rollout_stages SET status = 'open', opened_at = :at WHERE id = :id"
        ),
        {"at": at, "id": nxt.id},
    )
    _LOG.info(
        "rollout %s opened stage %s (%s) for %s hub(s)",
        rollout_id,
        nxt.position,
        nxt.name,
        nxt.total,
    )
    return StageGate(
        rollout_id=rollout_id,
        action="opened",
        reason=f"stage {nxt.position} ({nxt.name}) is open to {nxt.total} hub(s)",
        stage_id=nxt.id,
        stage_position=int(nxt.position),
        stage_name=str(nxt.name),
    )


def _halt(session: Session, rollout_id: UUID, stage: Any, at: datetime) -> StageGate:
    """Abort the stage and pause the whole rollout. Nothing else is offered."""
    reason = (
        f"stage {stage.position} ({stage.name}) had {stage.failed} failure(s), "
        f"over its budget of {stage.max_failures}"
    )
    session.execute(
        text(
            "UPDATE rollout_stages SET status = 'aborted', closed_at = :at "
            "WHERE id = :id"
        ),
        {"at": at, "id": stage.id},
    )
    session.execute(
        text(
            "UPDATE rollouts SET status = 'paused', halted_reason = :reason, "
            "updated_at = :at WHERE id = :id"
        ),
        {"reason": reason, "at": at, "id": rollout_id},
    )
    _LOG.error("rollout %s halted: %s", rollout_id, reason)
    return StageGate(
        rollout_id=rollout_id,
        action="halted",
        reason=reason,
        stage_id=stage.id,
        stage_position=int(stage.position),
        stage_name=str(stage.name),
    )


# -------------------------------------------------------------------- offers


def offers_for_hub(
    session: Session, hub_id: UUID, *, now: Optional[datetime] = None
) -> List[Offer]:
    """What this hub is being offered right now, in rollout order.

    A hub may legitimately be in two campaigns at once -- a hub image and a
    device firmware are different artifacts installed by different machinery --
    so this returns a list rather than pretending there is only ever one.

    The query is the enforcement of every gate above: an offer requires the
    rollout to be ``in_progress`` **and** the target's own stage to be ``open``,
    so pausing a rollout stops offers in the same instant, with nothing to
    unwind and no queue to drain.
    """
    at = _aware(now or _utcnow())
    rows = session.execute(
        text(
            """
            SELECT t.id AS target_id, t.rollout_id, t.state, t.attempts,
                   CASE WHEN t.state = 'rolled_back' THEN 'rollback' ELSE 'install' END
                       AS action,
                   CASE WHEN t.state = 'rolled_back' THEN prev.id ELSE rel.id END
                       AS artifact_id,
                   CASE WHEN t.state = 'rolled_back' THEN prev.artifact_kind
                        ELSE rel.artifact_kind END AS artifact_kind,
                   CASE WHEN t.state = 'rolled_back' THEN prev.component
                        ELSE rel.component END AS component,
                   CASE WHEN t.state = 'rolled_back' THEN prev.version
                        ELSE rel.version END AS version,
                   CASE WHEN t.state = 'rolled_back' THEN prev.storage_ref
                        ELSE rel.storage_ref END AS storage_ref,
                   CASE WHEN t.state = 'rolled_back' THEN prev.sha256
                        ELSE rel.sha256 END AS sha256,
                   CASE WHEN t.state = 'rolled_back' THEN prev.byte_size
                        ELSE rel.byte_size END AS byte_size
              FROM rollout_targets t
              JOIN rollouts r ON r.id = t.rollout_id
              JOIN rollout_stages s ON s.id = t.stage_id
              JOIN firmware_releases rel ON rel.id = t.release_id
              LEFT JOIN firmware_releases prev ON prev.id = t.from_release_id
             WHERE t.hub_id = :hub_id
               AND (
                     -- Going forward: the campaign is live and this rung is open.
                     (t.state IN ('pending', 'offered')
                      AND r.status = 'in_progress'
                      AND s.status = 'open')
                     -- Going back: a rollback is offered whatever the campaign's
                     -- state, because the campaign being paused is precisely why
                     -- the hub is being put back.
                  OR (t.state = 'rolled_back' AND t.completed_at IS NULL
                      AND prev.id IS NOT NULL)
                   )
             ORDER BY r.created_at, s.position
            """
        ),
        {"hub_id": hub_id},
    ).all()

    offers: List[Offer] = []
    for row in rows:
        offers.append(
            Offer(
                rollout_id=row.rollout_id,
                action=str(row.action),
                artifact_kind=str(row.artifact_kind),
                component=str(row.component),
                version=str(row.version),
                storage_ref=str(row.storage_ref),
                sha256=str(row.sha256),
                byte_size=row.byte_size,
            )
        )
        if row.state == "pending":
            # Recorded so that "offered but never reported" is distinguishable
            # from "never asked", which is the difference between a hub with a
            # broken updater and a hub that is simply offline.
            session.execute(
                text(
                    "UPDATE rollout_targets SET state = 'offered', offered_at = :at, "
                    "updated_at = :at WHERE id = :id"
                ),
                {"at": at, "id": row.target_id},
            )
    return offers


def record_result(
    session: Session,
    *,
    hub_id: UUID,
    rollout_id: UUID,
    state: str,
    error: Optional[str] = None,
    now: Optional[datetime] = None,
) -> str:
    """A hub says what happened. Returns the target's resulting state.

    ``failed`` is retried up to :data:`MAX_INSTALL_ATTEMPTS` -- the first failure
    is usually a truncated download -- and only then becomes terminal. When it
    does, the stage's failure budget is re-checked *here*, in the same
    transaction, rather than being left to the next sweep: a canary that has just
    blown its budget must stop the fleet now, not in a minute.

    A report for a rollback offer confirms the hub is back on its previous
    artifact and closes the target, without pretending the rollout succeeded.

    Raises:
        RolloutError: an unknown state, or no such target -- which is also what a
            hub in another tenant looks like, because the row is not visible.
    """
    if state not in REPORTABLE_STATES:
        raise RolloutError(
            f"unknown result {state!r}; expected one of {REPORTABLE_STATES}"
        )
    at = _aware(now or _utcnow())
    target = session.execute(
        text(
            "SELECT t.id, t.state, t.attempts, t.stage_id, rel.artifact_kind, "
            "rel.version FROM rollout_targets t "
            "JOIN firmware_releases rel ON rel.id = t.release_id "
            "WHERE t.hub_id = :hub_id AND t.rollout_id = :rollout_id FOR UPDATE OF t"
        ),
        {"hub_id": hub_id, "rollout_id": rollout_id},
    ).first()
    if target is None:
        raise RolloutError(f"hub {hub_id} is not in rollout {rollout_id}")

    if target.state == "rolled_back":
        if state == "succeeded":
            session.execute(
                text(
                    "UPDATE rollout_targets SET completed_at = :at, updated_at = :at, "
                    "last_error = NULL WHERE id = :id"
                ),
                {"at": at, "id": target.id},
            )
        elif state == "failed":
            session.execute(
                text(
                    "UPDATE rollout_targets SET attempts = attempts + 1, "
                    "last_error = :error, updated_at = :at WHERE id = :id"
                ),
                {"error": error, "at": at, "id": target.id},
            )
            _LOG.error(
                "hub %s could not go back to its previous image: %s", hub_id, error
            )
        return "rolled_back"

    if state == "installing":
        session.execute(
            text(
                "UPDATE rollout_targets SET state = 'installing', started_at = :at, "
                "updated_at = :at WHERE id = :id"
            ),
            {"at": at, "id": target.id},
        )
        return "installing"

    if state == "succeeded":
        session.execute(
            text(
                "UPDATE rollout_targets SET state = 'succeeded', completed_at = :at, "
                "updated_at = :at, last_error = NULL WHERE id = :id"
            ),
            {"at": at, "id": target.id},
        )
        if target.artifact_kind == "hub-image":
            # The hub row's version is what the next rollout reads to decide
            # where a rollback would go back to, so it has to move with reality.
            # A device firmware does not touch it: the hub is not the thing that
            # was flashed.
            session.execute(
                text(
                    "UPDATE hubs SET firmware_version = :version, updated_at = :at "
                    "WHERE id = :hub_id"
                ),
                {"version": target.version, "at": at, "hub_id": hub_id},
            )
        return "succeeded"

    attempts = int(target.attempts) + 1
    terminal = attempts >= MAX_INSTALL_ATTEMPTS
    session.execute(
        text(
            "UPDATE rollout_targets SET state = :state, attempts = :attempts, "
            "last_error = :error, updated_at = :at, "
            "completed_at = CASE WHEN :terminal THEN :at ELSE NULL END WHERE id = :id"
        ),
        {
            "state": "failed" if terminal else "pending",
            "attempts": attempts,
            "error": error,
            "at": at,
            "terminal": terminal,
            "id": target.id,
        },
    )
    _LOG.warning(
        "hub %s failed install attempt %d of %d in rollout %s: %s",
        hub_id,
        attempts,
        MAX_INSTALL_ATTEMPTS,
        rollout_id,
        error,
    )
    if terminal:
        # Halt now if this pushed the stage over its budget. Waiting for the next
        # sweep would let the remaining hubs in an open stage fetch the offer in
        # the meantime, which is exactly the blast radius staging exists to bound.
        stage = session.execute(
            text(
                "SELECT s.id, s.position, s.name, s.max_failures, "
                "count(t.id) FILTER (WHERE t.state = 'failed') AS failed "
                "FROM rollout_stages s LEFT JOIN rollout_targets t ON t.stage_id = s.id "
                "WHERE s.id = :stage_id AND s.status = 'open' "
                "GROUP BY s.id, s.position, s.name, s.max_failures"
            ),
            {"stage_id": target.stage_id},
        ).first()
        if stage is not None and int(stage.failed) > int(stage.max_failures):
            _halt(session, rollout_id, stage, at)
    return "failed" if terminal else "pending"


# ------------------------------------------------------------------ rollback


def roll_back(
    session: Session,
    rollout_id: UUID,
    *,
    reason: str,
    now: Optional[datetime] = None,
) -> RollbackResult:
    """Put every hub in this rollout back on the artifact it came from.

    What this does *not* do is reach into a house. It rewrites the target rows so
    that the next time each hub asks -- outbound, on its own schedule -- the offer
    it gets names its previous artifact. A hub that is offline stays offline and
    gets its rollback when it comes back, which is the only behaviour available to
    a service with no inbound path and, as it happens, the correct one.

    Hubs whose previous version has no release row cannot be offered anything;
    they are returned by id in ``unrecoverable`` because somebody has to deal with
    them by hand and a count would not tell them which houses.
    """
    at = _aware(now or _utcnow())
    rollout = session.execute(
        text("SELECT id, status FROM rollouts WHERE id = :id FOR UPDATE"),
        {"id": rollout_id},
    ).first()
    if rollout is None:
        raise UnknownRollout(f"no rollout {rollout_id} in this tenant")
    if rollout.status == "rolled_back":
        raise RolloutError(f"rollout {rollout_id} has already been rolled back")

    unrecoverable = [
        row.hub_id
        for row in session.execute(
            text(
                "SELECT hub_id FROM rollout_targets "
                "WHERE rollout_id = :id AND from_release_id IS NULL "
                "AND state IN ('offered', 'installing', 'succeeded') "
                "ORDER BY hub_id"
            ),
            {"id": rollout_id},
        ).all()
    ]

    rolled = session.execute(
        text(
            """
            UPDATE rollout_targets
               SET state = 'rolled_back',
                   completed_at = NULL,
                   offered_at = NULL,
                   attempts = 0,
                   last_error = NULL,
                   updated_at = :at
             WHERE rollout_id = :id
               AND from_release_id IS NOT NULL
               AND state IN ('offered', 'installing', 'succeeded', 'failed')
            """
        ),
        {"at": at, "id": rollout_id},
    ).rowcount

    # A hub that had not been offered anything yet does not need putting back;
    # marking it skipped keeps the count honest and stops it being offered later.
    skipped = session.execute(
        text(
            "UPDATE rollout_targets SET state = 'skipped', updated_at = :at "
            "WHERE rollout_id = :id AND state = 'pending'"
        ),
        {"at": at, "id": rollout_id},
    ).rowcount

    session.execute(
        text(
            "UPDATE rollout_stages SET status = 'aborted', "
            "closed_at = coalesce(closed_at, :at) "
            "WHERE rollout_id = :id AND status IN ('pending', 'open')"
        ),
        {"at": at, "id": rollout_id},
    )
    session.execute(
        text(
            "UPDATE rollouts SET status = 'rolled_back', rolled_back_at = :at, "
            "halted_reason = :reason, updated_at = :at WHERE id = :id"
        ),
        {"at": at, "reason": reason, "id": rollout_id},
    )
    _LOG.warning(
        "rollout %s rolled back (%s): %d hub(s) reverted, %d skipped, %d stranded",
        rollout_id,
        reason,
        rolled,
        skipped,
        len(unrecoverable),
    )
    return RollbackResult(
        rollout_id=rollout_id,
        rolled_back=int(rolled),
        skipped=int(skipped),
        unrecoverable=tuple(unrecoverable),
    )


# -------------------------------------------------------------------- reading


def rollout_view(session: Session, rollout_id: UUID) -> RolloutView:
    """One campaign, whole: the release, every rung, every hub."""
    head = session.execute(
        text(
            "SELECT r.id, r.name, r.status, r.release_id, r.halted_reason, "
            "r.started_at, r.completed_at, r.rolled_back_at, rel.component, "
            "rel.version FROM rollouts r "
            "JOIN firmware_releases rel ON rel.id = r.release_id WHERE r.id = :id"
        ),
        {"id": rollout_id},
    ).first()
    if head is None:
        raise UnknownRollout(f"no rollout {rollout_id} in this tenant")

    stage_rows = session.execute(
        text(
            "SELECT id, position, name, status, min_soak_s, max_failures, "
            "opened_at, closed_at FROM rollout_stages WHERE rollout_id = :id "
            "ORDER BY position"
        ),
        {"id": rollout_id},
    ).all()
    target_rows = session.execute(
        text(
            "SELECT t.id, t.hub_id, h.serial AS hub_serial, s.position AS stage_position, "
            "t.stage_id, t.state, t.attempts, t.from_version, t.last_error, "
            "t.completed_at, (t.from_release_id IS NOT NULL) AS can_roll_back "
            "FROM rollout_targets t "
            "JOIN hubs h ON h.id = t.hub_id "
            "JOIN rollout_stages s ON s.id = t.stage_id "
            "WHERE t.rollout_id = :id ORDER BY s.position, h.serial"
        ),
        {"id": rollout_id},
    ).all()

    by_stage: Dict[UUID, List[TargetView]] = {}
    for row in target_rows:
        by_stage.setdefault(row.stage_id, []).append(
            TargetView(
                id=row.id,
                hub_id=row.hub_id,
                hub_serial=str(row.hub_serial),
                stage_position=int(row.stage_position),
                state=str(row.state),
                attempts=int(row.attempts),
                from_version=row.from_version,
                can_roll_back=bool(row.can_roll_back),
                last_error=row.last_error,
                completed_at=row.completed_at,
            )
        )

    return RolloutView(
        id=head.id,
        name=str(head.name),
        status=str(head.status),
        release_id=head.release_id,
        component=str(head.component),
        version=str(head.version),
        halted_reason=head.halted_reason,
        started_at=head.started_at,
        completed_at=head.completed_at,
        rolled_back_at=head.rolled_back_at,
        stages=tuple(
            StageView(
                id=row.id,
                position=int(row.position),
                name=str(row.name),
                status=str(row.status),
                min_soak_s=int(row.min_soak_s),
                max_failures=int(row.max_failures),
                opened_at=row.opened_at,
                closed_at=row.closed_at,
                targets=tuple(by_stage.get(row.id, ())),
            )
            for row in stage_rows
        ),
    )


def list_rollouts(session: Session, *, limit: int = 100) -> List[Dict[str, Any]]:
    """This tenant's campaigns, newest first."""
    rows = session.execute(
        text(
            "SELECT r.id, r.name, r.status, r.halted_reason, r.started_at, "
            "r.completed_at, r.rolled_back_at, rel.component, rel.version "
            "FROM rollouts r JOIN firmware_releases rel ON rel.id = r.release_id "
            "ORDER BY r.created_at DESC LIMIT :limit"
        ),
        {"limit": limit},
    ).all()
    return [dict(row._mapping) for row in rows]


# -------------------------------------------------------------------- the API


class ReleaseIn(BaseModel):
    """A published artifact. ``extra="forbid"``: a stray field is a 422."""

    model_config = ConfigDict(extra="forbid")

    component: str
    version: str
    storage_ref: str
    sha256: str
    artifact_kind: str = "device-firmware"
    byte_size: Optional[int] = None
    notes: Optional[str] = None


class ReleaseOut(BaseModel):
    id: UUID
    artifact_kind: str
    component: str
    version: str
    storage_ref: str
    sha256: str
    byte_size: Optional[int] = None
    notes: Optional[str] = None
    published_at: datetime
    is_active: bool


class StageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    hub_ids: List[UUID]
    min_soak_s: int = 0
    max_failures: int = 0


class RolloutIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    release_id: UUID
    stages: List[StageIn] = Field(default_factory=list)


class RollbackIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str


class TargetOut(BaseModel):
    id: UUID
    hub_id: UUID
    hub_serial: str
    stage_position: int
    state: str
    attempts: int
    from_version: Optional[str] = None
    can_roll_back: bool = False
    last_error: Optional[str] = None
    completed_at: Optional[datetime] = None


class StageOut(BaseModel):
    id: UUID
    position: int
    name: str
    status: str
    min_soak_s: int
    max_failures: int
    opened_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None
    targets: List[TargetOut] = Field(default_factory=list)


class RolloutOut(BaseModel):
    id: UUID
    name: str
    status: str
    release_id: UUID
    component: str
    version: str
    halted_reason: Optional[str] = None
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    rolled_back_at: Optional[datetime] = None
    stages: List[StageOut] = Field(default_factory=list)


class GateOut(BaseModel):
    rollout_id: UUID
    action: str
    reason: str
    stage_position: Optional[int] = None
    stage_name: Optional[str] = None
    ready_at: Optional[datetime] = None


class RollbackOut(BaseModel):
    rollout_id: UUID
    rolled_back: int
    skipped: int
    unrecoverable: List[UUID] = Field(default_factory=list)


class OfferOut(BaseModel):
    """One artifact, offered to one hub. **The complete vocabulary.**

    Every field here names a *file*. There is no entity id, no channel, no
    desired state, no schedule and no command, and there is no way to add one
    without failing ``test_a_fleet_offer_can_only_name_an_artifact``. That test
    is the enforcement point for rule 1 on this endpoint: the strongest thing the
    cloud can say to a house is "there is a new image, here is its hash".
    """

    rollout_id: UUID
    action: str
    artifact_kind: str
    component: str
    version: str
    storage_ref: str
    sha256: str
    byte_size: Optional[int] = None


class OffersOut(BaseModel):
    offers: List[OfferOut] = Field(default_factory=list)


class ReportIn(BaseModel):
    """What a hub says about an install it attempted."""

    model_config = ConfigDict(extra="forbid")

    rollout_id: UUID
    state: str
    error: Optional[str] = None


class ReportAck(BaseModel):
    """Inert, like every other body a hub receives. It reads the status code."""

    state: str
    recorded_at: datetime


router = APIRouter(prefix="/v1/fleet", tags=["fleet"])


# ------------------------------------------------------------- hub-facing


@router.get("/offer", response_model=OffersOut)
def get_offer(context: HubRequest = Depends(hub_request)) -> OffersOut:
    """**Pulled by the hub.** What artifacts, if any, are on offer for it.

    Authenticated by the hub's own credential, so the tenant and the hub are both
    derived from the bearer token and neither is read from anything the caller
    put in a path or a query. A hub cannot ask about another hub, because there
    is no parameter with which to ask.
    """
    offers = offers_for_hub(context.session, context.identity.hub_id)
    return OffersOut(offers=[OfferOut(**vars(offer)) for offer in offers])


@router.post("/report", response_model=ReportAck)
def post_report(
    body: ReportIn, context: HubRequest = Depends(hub_request)
) -> ReportAck:
    """**Pushed by the hub.** How the install went.

    The hub's own queue also carries a ``fleet.*`` envelope through ``/v1/ingest``
    for the history, but this is the authoritative path: ingest stores what
    happened, and the ladder must not advance on a record that may still be
    sitting in a backlog behind a day of telemetry.
    """
    now = _utcnow()
    try:
        state = record_result(
            context.session,
            hub_id=context.identity.hub_id,
            rollout_id=body.rollout_id,
            state=body.state,
            error=body.error,
            now=now,
        )
    except RolloutError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    return ReportAck(state=state, recorded_at=now)


# --------------------------------------------------------- console-facing
#
# Every route below needs MANAGE_TENANT, which only a TenantAdmin holds. Firmware
# is the integrator's decision about their own fleet; an Owner runs a household
# and has no business starting a rollout across one.


@router.get("/releases", response_model=List[ReleaseOut])
def read_releases(
    principal: Principal = Depends(requires(Capability.READ_TENANT)),
    session: Session = Depends(tenant_db),
) -> List[ReleaseOut]:
    return [ReleaseOut(**row) for row in list_releases(session)]


@router.post("/releases", response_model=ReleaseOut, status_code=status.HTTP_201_CREATED)
def create_release(
    body: ReleaseIn,
    principal: Principal = Depends(requires(Capability.MANAGE_TENANT)),
    session: Session = Depends(tenant_db),
) -> ReleaseOut:
    try:
        release_id = publish_release(
            session,
            component=body.component,
            version=body.version,
            storage_ref=body.storage_ref,
            sha256=body.sha256,
            artifact_kind=body.artifact_kind,
            byte_size=body.byte_size,
            notes=body.notes,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    row = next(item for item in list_releases(session) if item["id"] == release_id)
    return ReleaseOut(**row)


@router.get("/rollouts", response_model=List[Dict[str, Any]])
def read_rollouts(
    principal: Principal = Depends(requires(Capability.READ_TENANT)),
    session: Session = Depends(tenant_db),
) -> List[Dict[str, Any]]:
    return list_rollouts(session)


@router.post("/rollouts", response_model=RolloutOut, status_code=status.HTTP_201_CREATED)
def create_rollout(
    body: RolloutIn,
    principal: Principal = Depends(requires(Capability.MANAGE_TENANT)),
    session: Session = Depends(tenant_db),
) -> RolloutOut:
    try:
        rollout_id = plan_rollout(
            session,
            name=body.name,
            release_id=body.release_id,
            stages=[
                StagePlan(
                    name=stage.name,
                    hub_ids=tuple(stage.hub_ids),
                    min_soak_s=stage.min_soak_s,
                    max_failures=stage.max_failures,
                )
                for stage in body.stages
            ],
            created_by=principal.user_id,
        )
    except UnknownRelease as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except RolloutError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _rollout_out(rollout_view(session, rollout_id))


@router.get("/rollouts/{rollout_id}", response_model=RolloutOut)
def read_rollout(
    rollout_id: UUID,
    principal: Principal = Depends(requires(Capability.READ_TENANT)),
    session: Session = Depends(tenant_db),
) -> RolloutOut:
    try:
        return _rollout_out(rollout_view(session, rollout_id))
    except UnknownRollout as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="no such rollout"
        ) from exc


@router.post("/rollouts/{rollout_id}/start", response_model=GateOut)
def start(
    rollout_id: UUID,
    principal: Principal = Depends(requires(Capability.MANAGE_TENANT)),
    session: Session = Depends(tenant_db),
) -> GateOut:
    try:
        gate = start_rollout(session, rollout_id)
    except UnknownRollout as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="no such rollout"
        ) from exc
    except RolloutError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _gate_out(gate)


@router.post("/rollouts/{rollout_id}/advance", response_model=GateOut)
def advance(
    rollout_id: UUID,
    principal: Principal = Depends(requires(Capability.MANAGE_TENANT)),
    session: Session = Depends(tenant_db),
) -> GateOut:
    """Ask the ladder to move. Safe to call on a timer; see :func:`advance_rollout`."""
    try:
        gate = advance_rollout(session, rollout_id)
    except UnknownRollout as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="no such rollout"
        ) from exc
    return _gate_out(gate)


@router.post("/rollouts/{rollout_id}/rollback", response_model=RollbackOut)
def rollback(
    rollout_id: UUID,
    body: RollbackIn,
    principal: Principal = Depends(requires(Capability.MANAGE_TENANT)),
    session: Session = Depends(tenant_db),
) -> RollbackOut:
    try:
        result = roll_back(session, rollout_id, reason=body.reason)
    except UnknownRollout as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="no such rollout"
        ) from exc
    except RolloutError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return RollbackOut(
        rollout_id=result.rollout_id,
        rolled_back=result.rolled_back,
        skipped=result.skipped,
        unrecoverable=list(result.unrecoverable),
    )


def _gate_out(gate: StageGate) -> GateOut:
    return GateOut(
        rollout_id=gate.rollout_id,
        action=gate.action,
        reason=gate.reason,
        stage_position=gate.stage_position,
        stage_name=gate.stage_name,
        ready_at=gate.ready_at,
    )


def _rollout_out(view: RolloutView) -> RolloutOut:
    return RolloutOut(
        id=view.id,
        name=view.name,
        status=view.status,
        release_id=view.release_id,
        component=view.component,
        version=view.version,
        halted_reason=view.halted_reason,
        started_at=view.started_at,
        completed_at=view.completed_at,
        rolled_back_at=view.rolled_back_at,
        stages=[
            StageOut(
                id=stage.id,
                position=stage.position,
                name=stage.name,
                status=stage.status,
                min_soak_s=stage.min_soak_s,
                max_failures=stage.max_failures,
                opened_at=stage.opened_at,
                closed_at=stage.closed_at,
                targets=[TargetOut(**vars(target)) for target in stage.targets],
            )
            for stage in view.stages
        ],
    )
