"""Event ingest: the one door the hub pushes things through.

WHAT COMES IN, AND WHAT DOES NOT GO OUT
---------------------------------------
``hub/veyviz_agent/cloud.py`` POSTs batches of envelopes and reads nothing back
but the status code. It has no receive side: no poll, no long-lived socket, no
inbound command handler. That is rule 1 seen from this end -- **control never
traverses the cloud** -- and it is why there is no endpoint in this file that
takes a hub id and a thing to do. The receipt returned by :func:`post_ingest` is
a count of what was stored; the hub discards it.

THE HARD PART IS THE BACKLOG
----------------------------
The interesting request is not the ordinary one. It is the one from a house whose
broadband was out from Tuesday morning until Wednesday lunchtime, whose hub has
been queueing durable records the whole time, and which now sends them in order,
sixty-four at a time, retrying any batch whose acknowledgement it did not see.
That client is at-least-once, so this server has to be the thing that makes
delivery exactly-once. Three failures are possible and all three are silent:

* **Double-counting.** A batch is stored, the ACK is lost in a dying tunnel, the
  hub re-sends it. Every alert in it fires twice and the customer is told twice
  about one leak. Prevented by ``events_idempotency_key`` -- and by the rule that
  only *newly inserted* events are routed, so re-ingesting a batch opens no
  alerts and rings no phones.
* **Dropping.** A hub whose store was wiped restarts its envelope counter at 1,
  and a naive ``(hub, id)`` key would silently swallow its first few hundred
  records as duplicates of a previous life. The idempotency key therefore
  includes a hash of the envelope's *content*, so a re-used id carrying new
  content is a new record. ``attempts`` is excluded from that hash because it
  changes on every retry.
* **Head-of-line blocking.** One malformed envelope in a batch of sixty-four
  must not fail the batch, because the hub re-sends failed batches from the
  front -- a permanently-rejected envelope would wedge the queue and *every*
  record behind it would be stuck for ever. So a bad envelope is reported in the
  receipt and the rest of the batch is stored, and the request succeeds.

WHO THE HUB IS
--------------
The credential is ``veyviz-hub.<tenant_id>.<secret>``. The tenant id in front is
not a claim of identity -- it is a routing hint, and it does exactly one thing:
it tells the server which tenant context to open before looking anything up. The
*secret* is what authenticates, and it is checked by finding a hub inside that
tenant whose stored hash matches. A credential naming the wrong tenant therefore
fails to match any hub and is refused, and no lookup anywhere in this file
touches a row outside a tenant context. That is the alternative to a global
"find the hub with this token" query, which would have to run with row level
security disabled -- a bypass on the one code path an unauthenticated client can
reach.

Tenant ids are not secret (``tenant_branding`` publishes them to the login
screen), so putting one in the credential gives away nothing that was not already
public, and it buys the property that the unauthenticated path never needs a
privileged connection.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Final, Iterator, List, Mapping, Optional, Sequence, Tuple
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Header, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from cloud import db as db_module
from cloud.api import alerts as alerts_module
from cloud.api.alerts import Notifier

_LOG = logging.getLogger("veyviz.cloud.ingest")

__all__ = [
    "ALERTING_PREFIXES",
    "CHECKIN_KINDS",
    "CLIP_KINDS",
    "CREDENTIAL_PREFIX",
    "EnvelopeError",
    "HubAuthError",
    "HubIdentity",
    "HubRequest",
    "IngestOutcome",
    "MAX_ENVELOPES_PER_BATCH",
    "NormalisedEnvelope",
    "RejectedEnvelope",
    "credential_hash",
    "hub_request",
    "hub_session",
    "ingest_batch",
    "mint_hub_credential",
    "normalise_envelope",
    "record_clip",
    "router",
]

#: How a hub credential starts, so a leaked one is recognisable in a log file and
#: a secret scanner can be taught a single pattern.
CREDENTIAL_PREFIX: Final[str] = "veyviz-hub"

#: Envelopes accepted in one request. The hub's own batch size is 64; this bound
#: exists for a client that is broken or hostile, not for the product. A batch
#: over the limit is refused with 413, which is a permanent failure the hub backs
#: off from rather than a timeout it retries into a loop.
MAX_ENVELOPES_PER_BATCH: Final[int] = 1000

#: Kinds that put something in front of a person. ``notify.push`` is what
#: ``CloudModule.send`` queues for every notification the hub decided to push.
ALERTING_PREFIXES: Final[Tuple[str, ...]] = ("alert", "notify")

#: The real assurance beat, as opposed to any other traffic.
CHECKIN_KINDS: Final[Tuple[str, ...]] = ("assurance.heartbeat",)

#: Kinds whose payload names a recording held in the integrator's own storage.
CLIP_KINDS: Final[Tuple[str, ...]] = ("clip", "guardian.visit_photo")

#: ``veyviz_agent.types.AlertTier`` -> this service's severity vocabulary. The
#: hub has already decided how loud something is; the cloud translates that
#: decision, it does not revisit it.
TIER_TO_SEVERITY: Final[Dict[str, str]] = {
    "safety": "safety",
    "financial": "info",
    "informational": "info",
}


class HubAuthError(PermissionError):
    """The credential was missing, malformed, or matched no hub."""


class EnvelopeError(ValueError):
    """One envelope in a batch was unusable. The rest of the batch is not."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _matches(kind: str, prefixes: Sequence[str]) -> bool:
    """Prefix match on dotted names, on segment boundaries only.

    ``notify`` matches ``notify.push`` and does not match ``notifyx``. The hub
    namespaces freely under a prefix, so matching on the string alone would make
    a future ``alerts_disabled`` kind route as an alert.
    """
    return any(kind == prefix or kind.startswith(prefix + ".") for prefix in prefixes)


# -------------------------------------------------------------- credentials


def credential_hash(credential: str) -> str:
    """SHA-256 of the whole credential, hex.

    A single fast hash rather than a password KDF, and that is the right choice
    *because of what the secret is*: 256 bits from ``secrets.token_urlsafe``,
    which has no dictionary to attack and no reuse across sites. A KDF protects
    low-entropy secrets that humans chose; here it would buy nothing and would
    put a deliberately slow function on the authentication path of every hub in
    the fleet.
    """
    return hashlib.sha256(credential.encode("utf-8")).hexdigest()


def _parse_credential(credential: str) -> Tuple[UUID, str]:
    """``veyviz-hub.<tenant>.<secret>`` -> (tenant, whole credential).

    Raises:
        HubAuthError: on any malformed value. The message never echoes the
            secret, because this is the one function whose failures get logged.
    """
    parts = credential.split(".")
    if len(parts) != 3 or parts[0] != CREDENTIAL_PREFIX or not parts[2]:
        raise HubAuthError("malformed hub credential")
    try:
        tenant_id = UUID(parts[1])
    except ValueError as exc:
        raise HubAuthError("malformed hub credential") from exc
    return tenant_id, credential


def mint_hub_credential(
    session: Session, hub_id: UUID, *, now: Optional[datetime] = None
) -> str:
    """Issue a hub's credential and store only its hash. **Returned once.**

    Called during commissioning, by an installer's tooling, on a session already
    bound to the tenant that owns the hub. It is a function and not an endpoint
    on purpose: the credential is the one value in this system that is legitimate
    to hand over exactly once, and an endpoint that returned it would eventually
    be called twice -- by a retry, by a refresh, by somebody debugging -- and the
    second call is the one that ends up in a log aggregator.

    Re-minting invalidates the previous credential, which is how a hub that was
    stolen or re-purposed is cut off.
    """
    tenant_id = db_module.current_tenant(session.connection())
    if tenant_id is None:  # pragma: no cover - tenant_session always sets it
        raise alerts_module.UnknownHub("no tenant context")
    credential = f"{CREDENTIAL_PREFIX}.{tenant_id}.{secrets.token_urlsafe(32)}"
    result = session.execute(
        text(
            "UPDATE hubs SET agent_token_hash = :hash, "
            "enrolled_at = coalesce(enrolled_at, :now), updated_at = :now "
            "WHERE id = :hub_id"
        ),
        {"hash": credential_hash(credential), "now": now or _utcnow(), "hub_id": hub_id},
    )
    if result.rowcount == 0:
        raise alerts_module.UnknownHub(f"no hub {hub_id} in this tenant")
    return credential


@dataclass(frozen=True)
class HubIdentity:
    """Which hub is on the other end of this request, proved by its credential."""

    tenant_id: UUID
    hub_id: UUID
    site_id: UUID
    serial: str
    name: str
    heartbeat_interval_s: int


@dataclass
class HubRequest:
    """An authenticated hub and the tenant-bound session serving its request."""

    identity: HubIdentity
    session: Session


def authenticate_hub(session: Session, credential: str) -> HubIdentity:
    """Find the hub this credential belongs to, inside the session's tenant.

    The session must already be bound to the tenant named in the credential; the
    lookup is then an ordinary tenant-scoped query and the policy does the rest.
    A credential for another integrator's hub finds nothing here, because that
    row is not visible -- the failure is the same one an invented token gets.
    """
    row = session.execute(
        text(
            "SELECT id, tenant_id, site_id, serial, name, heartbeat_interval_s "
            "FROM hubs WHERE agent_token_hash = :hash AND is_active"
        ),
        {"hash": credential_hash(credential)},
    ).first()
    if row is None:
        raise HubAuthError("no active hub matches that credential")
    return HubIdentity(
        tenant_id=row.tenant_id,
        hub_id=row.id,
        site_id=row.site_id,
        serial=str(row.serial),
        name=str(row.name),
        heartbeat_interval_s=int(row.heartbeat_interval_s),
    )


@contextmanager
def hub_session(credential: str) -> Iterator[HubRequest]:
    """Authenticate a hub and yield it a tenant-bound session.

    One transaction for the whole request: the tenant context is applied by
    ``cloud.db``'s ``after_begin`` hook and released when the transaction ends,
    so there is no cleanup here that could be skipped.
    """
    tenant_id, whole = _parse_credential(credential)
    with db_module.tenant_session(tenant_id) as session:
        identity = authenticate_hub(session, whole)
        yield HubRequest(identity=identity, session=session)


def hub_request(
    authorization: Optional[str] = Header(default=None),
) -> Iterator[HubRequest]:
    """FastAPI dependency: ``Authorization: Bearer <credential>`` -> a hub.

    Every hub-facing route in the service depends on this and on nothing else.
    The tenant is derived here, from the credential, and is never read from a
    path parameter, a query string or a body field -- so no handler below can be
    talked into serving the wrong integrator by a client that asks nicely.
    """
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="a hub credential is required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    credential = authorization.split(" ", 1)[1].strip()
    try:
        with hub_session(credential) as context:
            yield context
    except HubAuthError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="unknown hub credential",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc


# ---------------------------------------------------------------- envelopes


@dataclass(frozen=True)
class NormalisedEnvelope:
    """One envelope, validated, with its idempotency hash computed."""

    envelope_id: int
    kind: str
    occurred_at: Optional[datetime]
    payload: Dict[str, Any]
    attempts: int
    dedupe_hash: str

    @property
    def key(self) -> Tuple[int, str]:
        return (self.envelope_id, self.dedupe_hash)


@dataclass(frozen=True)
class RejectedEnvelope:
    """An envelope that could not be stored, and why. Reported, never retried."""

    envelope_id: Optional[int]
    reason: str


def _content_hash(kind: str, at: Optional[str], payload: Mapping[str, Any]) -> str:
    """Hash of what the house said, ignoring how many times it has tried to say it.

    ``sort_keys`` so that two JSON renderings of the same dict hash the same, and
    ``default=str`` so an exotic value produces a stable string rather than an
    exception on the ingest path.
    """
    canonical = json.dumps(
        {"kind": kind, "at": at, "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def normalise_envelope(raw: Mapping[str, Any]) -> NormalisedEnvelope:
    """Validate one envelope from the wire.

    Deliberately forgiving about everything that is not load-bearing: a missing
    ``attempts`` is zero, an unparseable ``at`` becomes NULL and the reception
    time is used instead. Only ``id`` and ``kind`` are refused, because without
    them the record cannot be de-duplicated or routed and storing it would just
    be a row nobody can ever act on.

    Raises:
        EnvelopeError: with a reason the receipt can carry back.
    """
    if not isinstance(raw, Mapping):
        raise EnvelopeError("envelope is not an object")
    try:
        envelope_id = int(raw["id"])
    except (KeyError, TypeError, ValueError) as exc:
        raise EnvelopeError("envelope id is missing or not an integer") from exc
    if envelope_id <= 0:
        raise EnvelopeError("envelope id must be positive")

    kind = raw.get("kind")
    if not isinstance(kind, str) or not kind.strip():
        raise EnvelopeError("envelope kind is missing")
    kind = kind.strip()

    raw_at = raw.get("at")
    occurred_at: Optional[datetime] = None
    if isinstance(raw_at, str) and raw_at:
        try:
            occurred_at = datetime.fromisoformat(raw_at)
        except ValueError:
            # A clock the hub could not read is not a reason to lose the record.
            _LOG.debug("envelope %s carried an unreadable timestamp %r", envelope_id, raw_at)
    elif isinstance(raw_at, datetime):
        occurred_at = raw_at
    if occurred_at is not None and occurred_at.tzinfo is None:
        occurred_at = occurred_at.replace(tzinfo=timezone.utc)

    payload = raw.get("payload")
    if payload is None:
        payload = {}
    if not isinstance(payload, Mapping):
        raise EnvelopeError("envelope payload is not an object")

    try:
        attempts = max(0, int(raw.get("attempts") or 0))
    except (TypeError, ValueError):
        attempts = 0

    return NormalisedEnvelope(
        envelope_id=envelope_id,
        kind=kind,
        occurred_at=occurred_at,
        payload=dict(payload),
        attempts=attempts,
        dedupe_hash=_content_hash(
            kind,
            raw_at if isinstance(raw_at, str) else None,
            payload,
        ),
    )


# ------------------------------------------------------------------- ingest


@dataclass(frozen=True)
class IngestOutcome:
    """What one batch did. Counts, not opinions."""

    received: int
    accepted: int
    duplicates: int
    rejected: Tuple[RejectedEnvelope, ...] = ()
    event_ids: Tuple[UUID, ...] = ()
    alert_ids: Tuple[UUID, ...] = ()
    clip_ids: Tuple[UUID, ...] = ()
    heartbeats: int = 0
    #: Notifications actually sent while handling this batch.
    deliveries: Tuple[alerts_module.Delivery, ...] = ()


def ingest_batch(
    session: Session,
    identity: HubIdentity,
    envelopes: Sequence[Mapping[str, Any]],
    *,
    now: Optional[datetime] = None,
    notifier: Optional[Notifier] = None,
) -> IngestOutcome:
    """Store a batch, route what is new, and tell the caller what happened.

    The order of the four steps is the design:

    1. **Normalise**, collecting rejects rather than failing the batch.
    2. **Insert**, in one statement, with ``ON CONFLICT DO NOTHING`` on the
       idempotency key. What comes back from ``RETURNING`` is exactly the set of
       envelopes this service had not seen before.
    3. **Check in.** The hub is alive because it is talking to us, whether or not
       anything in the batch was new -- a re-sent batch after a day offline is
       proof of life, and the check-in is stamped with reception time.
    4. **Route only what was inserted.** This is the line that keeps a customer
       from being told twice about one leak when a tunnel dies between the
       insert and the acknowledgement.
    """
    at = now or _utcnow()
    if len(envelopes) > MAX_ENVELOPES_PER_BATCH:
        raise EnvelopeError(
            f"batch of {len(envelopes)} exceeds the limit of "
            f"{MAX_ENVELOPES_PER_BATCH} envelopes"
        )

    normalised: List[NormalisedEnvelope] = []
    rejected: List[RejectedEnvelope] = []
    seen: Dict[Tuple[int, str], NormalisedEnvelope] = {}
    duplicates = 0

    for raw in envelopes:
        try:
            envelope = normalise_envelope(raw)
        except EnvelopeError as exc:
            candidate = raw.get("id") if isinstance(raw, Mapping) else None
            rejected.append(
                RejectedEnvelope(
                    envelope_id=candidate if isinstance(candidate, int) else None,
                    reason=str(exc),
                )
            )
            continue
        if envelope.key in seen:
            # The same envelope twice inside one POST. Counted as a duplicate
            # here rather than left to the unique index, so the receipt's numbers
            # add up to what the hub sent.
            duplicates += 1
            continue
        seen[envelope.key] = envelope
        normalised.append(envelope)

    stored = _insert_events(session, identity, normalised, received_at=at)
    duplicates += len(normalised) - len(stored)

    accepted = [envelope for envelope in normalised if envelope.key in stored]
    heartbeats = sum(1 for envelope in accepted if envelope.kind in CHECKIN_KINDS)

    # Late import: heartbeat.py depends on this module for hub authentication, so
    # importing it at module scope would close a cycle. The dependency in this
    # direction is one function call and is written here rather than inlined so
    # that the check-in rule lives in exactly one place.
    from cloud.api.heartbeat import record_checkin

    record_checkin(
        session,
        hub_id=identity.hub_id,
        at=at,
        heartbeats=heartbeats,
        notifier=notifier,
    )

    alert_ids: List[UUID] = []
    clip_ids: List[UUID] = []
    for envelope in accepted:
        event_id = stored[envelope.key]
        if _matches(envelope.kind, CLIP_KINDS):
            clip_id = _record_clip_from_envelope(session, identity, envelope, event_id)
            if clip_id is not None:
                clip_ids.append(clip_id)
        if _matches(envelope.kind, ALERTING_PREFIXES):
            alert = _open_alert_from_envelope(session, identity, envelope, event_id, at)
            if alert is not None:
                alert_ids.append(alert)

    deliveries = alerts_module.dispatch_due(session, now=at, notifier=notifier)

    return IngestOutcome(
        received=len(envelopes),
        accepted=len(accepted),
        duplicates=duplicates,
        rejected=tuple(rejected),
        event_ids=tuple(stored.values()),
        alert_ids=tuple(alert_ids),
        clip_ids=tuple(clip_ids),
        heartbeats=heartbeats,
        deliveries=tuple(deliveries),
    )


def _insert_events(
    session: Session,
    identity: HubIdentity,
    envelopes: Sequence[NormalisedEnvelope],
    *,
    received_at: datetime,
) -> Dict[Tuple[int, str], UUID]:
    """Insert a whole batch in one statement. Returns only what was new.

    One statement rather than one per envelope, because the shape this has to
    survive is a day's backlog arriving as fast as the hub can post it. The
    values travel as arrays and are unnested server-side; ``ON CONFLICT DO
    NOTHING`` on the named idempotency constraint makes a re-sent batch a no-op,
    and ``RETURNING`` tells us precisely which rows were created so that only
    those get routed.

    Everything is passed as ``text[]`` and cast column by column. Uniform arrays
    keep the parameter types unambiguous for an empty or all-NULL column, where
    inference would otherwise fail on a batch that happens to carry no
    timestamps.
    """
    if not envelopes:
        return {}

    rows = session.execute(
        text(
            """
            INSERT INTO events
                (tenant_id, hub_id, envelope_id, kind, dedupe_hash, occurred_at,
                 received_at, payload, attempts)
            SELECT veyviz_current_tenant(), :hub_id, e.envelope_id::bigint, e.kind,
                   e.dedupe_hash, e.occurred_at::timestamptz, :received_at,
                   e.payload::jsonb, e.attempts::integer
              FROM unnest(
                       CAST(:envelope_ids AS text[]),
                       CAST(:kinds AS text[]),
                       CAST(:hashes AS text[]),
                       CAST(:occurred AS text[]),
                       CAST(:payloads AS text[]),
                       CAST(:attempts AS text[])
                   ) AS e(envelope_id, kind, dedupe_hash, occurred_at, payload, attempts)
            ON CONFLICT ON CONSTRAINT events_idempotency_key DO NOTHING
            RETURNING id, envelope_id, dedupe_hash
            """
        ),
        {
            "hub_id": identity.hub_id,
            "received_at": received_at,
            "envelope_ids": [str(e.envelope_id) for e in envelopes],
            "kinds": [e.kind for e in envelopes],
            "hashes": [e.dedupe_hash for e in envelopes],
            "occurred": [
                e.occurred_at.isoformat() if e.occurred_at is not None else None
                for e in envelopes
            ],
            "payloads": [json.dumps(e.payload, default=str) for e in envelopes],
            "attempts": [str(e.attempts) for e in envelopes],
        },
    ).all()
    return {(int(row.envelope_id), str(row.dedupe_hash)): row.id for row in rows}


def _open_alert_from_envelope(
    session: Session,
    identity: HubIdentity,
    envelope: NormalisedEnvelope,
    event_id: UUID,
    at: datetime,
) -> Optional[UUID]:
    """Turn a ``notify.*`` / ``alert.*`` envelope into an alert with a chain.

    The hub has already applied its own tiering, dismissals and repeat windows --
    ``veyviz_agent/notify.py`` is emphatic that nothing second-guesses the
    decision to push -- so this translates the decision rather than re-taking it.
    An envelope that reached this service is one the house wanted a person to
    know about.

    The dedupe key carries the envelope id, so two genuine pushes about the same
    fridge an hour apart are two alerts. Re-delivery of one envelope cannot get
    here at all: only newly inserted events are routed.
    """
    payload = envelope.payload
    kind = str(payload.get("type") or envelope.kind)
    severity = _severity_of(payload)
    summary = str(
        payload.get("message")
        or payload.get("summary")
        or f"{kind} from {identity.name}"
    )
    detail: Dict[str, Any] = dict(payload)
    detail.setdefault("event_kind", envelope.kind)
    detail.setdefault("hub_serial", identity.serial)
    try:
        record = alerts_module.open_alert(
            session,
            hub_id=identity.hub_id,
            kind=kind,
            summary=summary,
            severity=severity,
            detail=detail,
            dedupe_key=f"{kind}#{envelope.envelope_id}",
            event_id=event_id,
            now=at,
        )
    except alerts_module.UnknownHub:  # pragma: no cover - the hub just authenticated
        _LOG.error("hub %s vanished mid-batch", identity.hub_id)
        return None
    return record.id if record.created else None


def _severity_of(payload: Mapping[str, Any]) -> str:
    """The hub's tier, the payload's own severity, or ``warning``."""
    tier = payload.get("tier")
    if isinstance(tier, str) and tier in TIER_TO_SEVERITY:
        return TIER_TO_SEVERITY[tier]
    severity = payload.get("severity")
    if isinstance(severity, str) and severity in alerts_module.SEVERITIES:
        return severity
    return "warning"


def _record_clip_from_envelope(
    session: Session,
    identity: HubIdentity,
    envelope: NormalisedEnvelope,
    event_id: UUID,
) -> Optional[UUID]:
    """Store the clip reference an envelope names, if it names one."""
    payload = envelope.payload
    reference = payload.get("reference") or payload.get("storage_ref")
    if not isinstance(reference, str) or not reference:
        _LOG.debug("clip envelope %s carried no reference", envelope.envelope_id)
        return None
    return record_clip(
        session,
        identity,
        storage_ref=reference,
        event_id=event_id,
        media_type=str(payload.get("media_type") or "video/mp4"),
        byte_size=_maybe_int(payload.get("byte_size")),
        duration_s=_maybe_float(payload.get("duration_s")),
        sha256=payload.get("sha256") if isinstance(payload.get("sha256"), str) else None,
        captured_at=envelope.occurred_at,
    )


def _maybe_int(value: Any) -> Optional[int]:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _maybe_float(value: Any) -> Optional[float]:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def record_clip(
    session: Session,
    identity: HubIdentity,
    *,
    storage_ref: str,
    event_id: Optional[UUID] = None,
    media_type: str = "video/mp4",
    storage_backend: str = "object-store",
    byte_size: Optional[int] = None,
    duration_s: Optional[float] = None,
    sha256: Optional[str] = None,
    captured_at: Optional[datetime] = None,
    retain_until: Optional[datetime] = None,
) -> Optional[UUID]:
    """Store a *reference* to a recording. Never the recording.

    The bytes are uploaded by the hub straight to the integrator's object storage
    and never pass through this service -- Phase 6's rule is that frames do not
    leave the house except as the recording the customer asked for, and a video
    inside a Postgres row would be that rule broken by a column type. The schema
    refuses an inline ``data:`` reference for the same reason.

    Returns ``None`` when this exact reference is already on file, which is what
    a re-sent envelope looks like.
    """
    row = session.execute(
        text(
            """
            INSERT INTO clips
                (tenant_id, hub_id, event_id, storage_ref, storage_backend,
                 media_type, byte_size, duration_s, sha256, captured_at,
                 retain_until)
            VALUES
                (veyviz_current_tenant(), :hub_id, :event_id, :storage_ref,
                 :storage_backend, :media_type, :byte_size, :duration_s,
                 :sha256, :captured_at, :retain_until)
            ON CONFLICT (tenant_id, hub_id, storage_ref) DO NOTHING
            RETURNING id
            """
        ),
        {
            "hub_id": identity.hub_id,
            "event_id": event_id,
            "storage_ref": storage_ref,
            "storage_backend": storage_backend,
            "media_type": media_type,
            "byte_size": byte_size,
            "duration_s": duration_s,
            "sha256": sha256,
            "captured_at": captured_at,
            "retain_until": retain_until,
        },
    ).first()
    return row.id if row is not None else None


# ------------------------------------------------------------------- the API


class IngestIn(BaseModel):
    """The body ``HttpsTransport.send`` posts.

    Envelopes are untyped mappings on purpose. Validating them with a strict
    model would make one bad envelope a 422 for the whole batch, and the hub
    re-sends failed batches from the front -- so a single malformed record would
    wedge the queue behind it for ever. They are checked one at a time by
    :func:`normalise_envelope` instead, and the bad ones come back in the receipt.
    """

    envelopes: List[Dict[str, Any]] = Field(default_factory=list)


class RejectedOut(BaseModel):
    id: Optional[int] = None
    reason: str


class IngestReceipt(BaseModel):
    """What was stored. **Not a reply the hub acts on.**

    ``hub/veyviz_agent/cloud.py`` reads the status code and discards this body;
    it has no receive side at all. Every field here is a count of something that
    already happened -- there is no field a future version could quietly start
    using to tell a house what to do.
    """

    received: int
    accepted: int
    duplicates: int
    rejected: List[RejectedOut] = Field(default_factory=list)
    alerts_opened: int = 0
    clips_recorded: int = 0


class ClipIn(BaseModel):
    """A clip reference posted on its own, after the upload finished."""

    storage_ref: str
    event_id: Optional[UUID] = None
    media_type: str = "video/mp4"
    storage_backend: str = "object-store"
    byte_size: Optional[int] = None
    duration_s: Optional[float] = None
    sha256: Optional[str] = None
    captured_at: Optional[datetime] = None
    retain_until: Optional[datetime] = None


class ClipOut(BaseModel):
    id: Optional[UUID] = None
    stored: bool


router = APIRouter(prefix="/v1", tags=["ingest"])


@router.post("/ingest", response_model=IngestReceipt)
def post_ingest(
    body: IngestIn,
    context: HubRequest = Depends(hub_request),
) -> IngestReceipt:
    """Accept a batch of envelopes from a hub.

    Returns 200 for a batch that was stored, for a batch that was entirely
    duplicates, and for a batch in which some envelopes were unusable. All three
    mean the same thing to the hub: *you may drop these from your queue*. The one
    failure that is not a 200 is a batch bigger than the service will look at,
    which is a broken client rather than a house with a backlog.
    """
    try:
        outcome = ingest_batch(context.session, context.identity, body.envelopes)
    except EnvelopeError as exc:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=str(exc)
        ) from exc
    return IngestReceipt(
        received=outcome.received,
        accepted=outcome.accepted,
        duplicates=outcome.duplicates,
        rejected=[
            RejectedOut(id=item.envelope_id, reason=item.reason)
            for item in outcome.rejected
        ],
        alerts_opened=len(outcome.alert_ids),
        clips_recorded=len(outcome.clip_ids),
    )


@router.post("/clips", response_model=ClipOut)
def post_clip(
    body: ClipIn = Body(...),
    context: HubRequest = Depends(hub_request),
) -> ClipOut:
    """Register a recording the hub has already uploaded to object storage.

    Separate from ingest because the upload and the reference have different
    failure modes: the upload is large and slow and belongs between the hub and
    the bucket, while the reference is a few hundred bytes that must land here
    even if the batch queue is backed up behind a day of telemetry.
    """
    clip_id = record_clip(
        context.session,
        context.identity,
        storage_ref=body.storage_ref,
        event_id=body.event_id,
        media_type=body.media_type,
        storage_backend=body.storage_backend,
        byte_size=body.byte_size,
        duration_s=body.duration_s,
        sha256=body.sha256,
        captured_at=body.captured_at,
        retain_until=body.retain_until,
    )
    return ClipOut(id=clip_id, stored=clip_id is not None)
