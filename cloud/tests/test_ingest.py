"""Ingest: exactly-once storage of an at-least-once queue, and no way back in.

Every test here runs against the real PostgreSQL built by ``conftest.py``, and
the isolation assertions go through ``raw_app_sql`` -- a bare psycopg connection
running SQL the test wrote -- for the reason that file gives: a test that reads
through the application's own query layer can be made to pass by that layer's
filtering, and would then be evidence about the application rather than about
the database.

The centre of gravity is :func:`test_a_reconnecting_hub_floods_a_days_backlog`.
That is the request this endpoint exists to survive.
"""

from __future__ import annotations

import ast
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from cloud import db as db_module
from cloud.api import alerts as alerts_module
from cloud.api import heartbeat as heartbeat_module
from cloud.api import ingest as ingest_module
from cloud.api.ingest import EnvelopeError, HubIdentity, ingest_batch, mint_hub_credential

from cloud.tests.conftest import SeededTenant, TwoTenants  # noqa: F401  (typing)

T0 = datetime(2026, 3, 1, 8, 0, tzinfo=timezone.utc)


# ------------------------------------------------------------------ helpers


@pytest.fixture()
def notifier() -> alerts_module.MemoryNotifier:
    """A gateway that records instead of ringing a phone."""
    return alerts_module.MemoryNotifier()


@pytest.fixture()
def enrol() -> Callable[[SeededTenant], str]:
    """``enrol(tenant)`` -> the hub credential, minted once and returned once."""

    def _enrol(tenant: SeededTenant) -> str:
        with db_module.tenant_session(tenant.tenant_id) as session:
            return mint_hub_credential(session, tenant.hub_id, now=T0)

    return _enrol


@pytest.fixture()
def identify() -> Callable[[str], HubIdentity]:
    """``identify(credential)`` -> the HubIdentity it proves."""

    def _identify(credential: str) -> HubIdentity:
        with ingest_module.hub_session(credential) as context:
            return context.identity

    return _identify


@pytest.fixture()
def api() -> Iterator[TestClient]:
    """The hub-facing half of the API, mounted on a bare app."""
    application = FastAPI()
    application.include_router(ingest_module.router)
    application.include_router(heartbeat_module.router)
    with TestClient(application) as client:
        yield client


def envelope(
    envelope_id: int,
    kind: str = "telemetry.power",
    *,
    payload: Dict[str, Any] | None = None,
    at: datetime | None = None,
    attempts: int = 0,
) -> Dict[str, Any]:
    """An envelope shaped exactly like ``veyviz_agent.cloud.Envelope.as_dict``."""
    moment = at or (T0 + timedelta(seconds=envelope_id))
    return {
        "id": envelope_id,
        "kind": kind,
        "at": moment.isoformat(),
        "payload": payload if payload is not None else {"watts": 120.5},
        "attempts": attempts,
    }


def push(envelope_id: int, message: str, *, tier: str = "safety") -> Dict[str, Any]:
    """A ``notify.push`` envelope, in the shape ``notify.Notification`` renders."""
    return envelope(
        envelope_id,
        "notify.push",
        payload={
            "type": "water_leak",
            "tier": tier,
            "channel": "push",
            "message": message,
            "reason": "the hub decided to push this",
            "class": "water_leak",
            "detail": {"room": "utility"},
        },
    )


def _count(session: Session, table: str) -> int:
    return int(session.execute(text(f"SELECT count(*) FROM {table}")).scalar_one())


# ============================================================ storing a batch


def test_a_batch_is_stored_and_the_hub_is_seen(
    tenants: TwoTenants,
    enrol: Callable[[SeededTenant], str],
    identify: Callable[[str], HubIdentity],
    notifier: alerts_module.MemoryNotifier,
) -> None:
    """The ordinary case: three envelopes in, three rows out, hub marked alive."""
    credential = enrol(tenants.alpha)
    identity = identify(credential)

    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        outcome = ingest_batch(
            session,
            identity,
            [envelope(1), envelope(2, "assurance.heartbeat", payload={"live": True}),
             envelope(3, "report.monthly", payload={"rupees": 1840.0})],
            now=T0,
            notifier=notifier,
        )
        assert (outcome.received, outcome.accepted, outcome.duplicates) == (3, 3, 0)
        assert outcome.rejected == ()
        assert outcome.heartbeats == 1
        assert _count(session, "events") == 3

        seen = session.execute(
            text("SELECT last_seen_at FROM hubs WHERE id = :h"),
            {"h": tenants.alpha.hub_id},
        ).scalar_one()
        assert seen == T0

        checkin = session.execute(
            text(
                "SELECT last_checkin_at, last_heartbeat_at, checkins "
                "FROM hub_monitoring WHERE hub_id = :h"
            ),
            {"h": tenants.alpha.hub_id},
        ).one()
        assert checkin.last_checkin_at == T0
        assert checkin.last_heartbeat_at == T0
        assert checkin.checkins == 1


def test_an_envelope_with_no_clock_is_still_stored(
    tenants: TwoTenants,
    enrol: Callable[[SeededTenant], str],
    identify: Callable[[str], HubIdentity],
) -> None:
    """``at: null`` is a hub that could not read its clock, not a bad record.

    Losing the record would be losing evidence about the house to protect a
    column that is allowed to be NULL; queries coalesce it with the reception
    time instead.
    """
    identity = identify(enrol(tenants.alpha))
    raw = envelope(1)
    raw["at"] = None

    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        outcome = ingest_batch(session, identity, [raw], now=T0)
        assert outcome.accepted == 1
        row = session.execute(
            text("SELECT occurred_at, received_at FROM events")
        ).one()
    assert row.occurred_at is None
    assert row.received_at == T0


# ================================================== the backlog, and duplicates


def test_a_replayed_batch_is_stored_once_and_alerts_once(
    tenants: TwoTenants,
    enrol: Callable[[SeededTenant], str],
    identify: Callable[[str], HubIdentity],
    notifier: alerts_module.MemoryNotifier,
) -> None:
    """The lost acknowledgement, which is the common case and not the rare one.

    The hub stored the batch, the ACK died in a tunnel that was already failing,
    and the same sixty-four envelopes arrive again with ``attempts`` bumped. If
    this test fails, a customer is told twice about one leak -- which is the
    fastest way to teach them that the alerts are noise.
    """
    identity = identify(enrol(tenants.alpha))
    batch = [envelope(1), push(2, "Water on the utility floor"), envelope(3)]

    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        first = ingest_batch(session, identity, batch, now=T0, notifier=notifier)
        assert first.accepted == 3
        assert len(first.alert_ids) == 1

    # The retry: identical envelopes, one more attempt each. `attempts` is
    # excluded from the idempotency hash precisely so this is recognisable.
    retry = [dict(item, attempts=item["attempts"] + 1) for item in batch]
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        second = ingest_batch(
            session, identity, retry, now=T0 + timedelta(seconds=30), notifier=notifier
        )
        assert second.accepted == 0
        assert second.duplicates == 3
        assert second.alert_ids == ()
        assert _count(session, "events") == 3
        assert _count(session, "alerts") == 1

    # And one delivery, not two: the customer's phone rang once.
    assert len(notifier.delivered) == 1


def test_the_same_envelope_twice_inside_one_batch_is_counted_once(
    tenants: TwoTenants,
    enrol: Callable[[SeededTenant], str],
    identify: Callable[[str], HubIdentity],
) -> None:
    """A duplicate inside a single POST is a duplicate, not a unique violation."""
    identity = identify(enrol(tenants.alpha))
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        outcome = ingest_batch(
            session, identity, [envelope(7), envelope(7), envelope(8)], now=T0
        )
        assert (outcome.accepted, outcome.duplicates) == (2, 1)
        assert _count(session, "events") == 2


def test_a_reconnecting_hub_floods_a_days_backlog(
    tenants: TwoTenants,
    enrol: Callable[[SeededTenant], str],
    identify: Callable[[str], HubIdentity],
    notifier: alerts_module.MemoryNotifier,
) -> None:
    """A day offline, then everything at once, with two batches re-sent.

    This is the shape of the request the endpoint exists for. Five hundred
    envelopes produced between 08:00 and 22:00 yesterday, queued on the hub,
    delivered sixty-four at a time at 09:00 today, with batches three and seven
    arriving twice because their acknowledgements were lost on the way back.

    Three properties, and all three are silent when they break:
      * nothing is stored twice (idempotency key),
      * nothing is dropped (every id in, every id on file),
      * nothing alerts twice (only newly inserted events are routed).
    """
    identity = identify(enrol(tenants.alpha))
    produced_from = T0 - timedelta(days=1)

    backlog: List[Dict[str, Any]] = []
    for index in range(1, 501):
        moment = produced_from + timedelta(minutes=index)
        if index % 50 == 0:
            backlog.append(dict(push(index, f"Alert {index}"), at=moment.isoformat()))
        elif index % 10 == 0:
            backlog.append(
                envelope(index, "assurance.heartbeat", payload={"live": True}, at=moment)
            )
        else:
            backlog.append(envelope(index, at=moment))

    batches = [backlog[start : start + 64] for start in range(0, len(backlog), 64)]
    delivery_order = list(range(len(batches)))
    delivery_order.insert(4, 3)  # batch 3's ACK was lost
    delivery_order.insert(9, 7)  # and batch 7's

    accepted = duplicates = 0
    at = T0
    for position, index in enumerate(delivery_order):
        at = T0 + timedelta(seconds=position)
        with db_module.tenant_session(tenants.alpha.tenant_id) as session:
            outcome = ingest_batch(
                session, identity, batches[index], now=at, notifier=notifier
            )
            accepted += outcome.accepted
            duplicates += outcome.duplicates
            assert outcome.rejected == ()

    assert accepted == 500, "the backlog lost records"
    assert duplicates == len(batches[3]) + len(batches[7])

    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        assert _count(session, "events") == 500
        stored_ids = session.execute(
            text("SELECT envelope_id FROM events ORDER BY envelope_id")
        ).scalars().all()
        assert stored_ids == list(range(1, 501))
        # Ten alerts: one per notify.push, none per re-send.
        assert _count(session, "alerts") == 10
        # Forty heartbeats -- every tenth envelope except the ten that were
        # alerts -- counted once each despite two batches arriving twice.
        beats = session.execute(
            text("SELECT checkins FROM hub_monitoring WHERE hub_id = :h"),
            {"h": tenants.alpha.hub_id},
        ).scalar_one()
        assert beats == 40
        # And the hub is alive *now*, not at the time the payloads were made.
        last = session.execute(
            text("SELECT last_checkin_at FROM hub_monitoring WHERE hub_id = :h"),
            {"h": tenants.alpha.hub_id},
        ).scalar_one()
        assert last == at

    assert len(notifier.delivered) == 10


def test_a_hub_that_lost_its_store_and_restarted_its_counter_is_not_swallowed(
    tenants: TwoTenants,
    enrol: Callable[[SeededTenant], str],
    identify: Callable[[str], HubIdentity],
) -> None:
    """Envelope id 1 for the second time in a hub's life is a new record.

    An SD card is replaced, the queue file is gone, and ``_next_id`` starts again
    at 1. Keying idempotency on ``(hub, id)`` alone would silently discard the
    first few hundred records of the hub's new life -- silently, because from the
    outside a discarded duplicate and a stored record look identical. The content
    hash in the key is what tells them apart.
    """
    identity = identify(enrol(tenants.alpha))
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        ingest_batch(session, identity, [envelope(1, payload={"watts": 10.0})], now=T0)

    reborn = envelope(1, payload={"watts": 4000.0}, at=T0 + timedelta(hours=2))
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        outcome = ingest_batch(session, identity, [reborn], now=T0 + timedelta(hours=2))
        assert outcome.accepted == 1, "the hub's new life was mistaken for its old one"
        assert _count(session, "events") == 2


# ============================================================== bad envelopes


def test_one_unusable_envelope_does_not_wedge_the_queue(
    tenants: TwoTenants,
    enrol: Callable[[SeededTenant], str],
    identify: Callable[[str], HubIdentity],
) -> None:
    """The batch succeeds, the bad record is reported, the rest is stored.

    Failing the batch would be worse than losing the one record: the hub re-sends
    a failed batch from the front, so a permanently-unstorable envelope would
    block every record queued behind it for as long as the hub lives.
    """
    identity = identify(enrol(tenants.alpha))
    batch = [
        envelope(1),
        {"kind": "telemetry.power", "payload": {}},          # no id
        {"id": 2, "payload": {}},                             # no kind
        {"id": -3, "kind": "telemetry.power"},                # not a real id
        {"id": 4, "kind": "telemetry.power", "payload": []},  # payload is not an object
        envelope(5),
    ]
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        outcome = ingest_batch(session, identity, batch, now=T0)
        assert outcome.accepted == 2
        assert len(outcome.rejected) == 4
        assert _count(session, "events") == 2
    reasons = " ".join(item.reason for item in outcome.rejected)
    assert "id" in reasons and "kind" in reasons


def test_an_oversized_batch_is_refused_rather_than_stored(
    tenants: TwoTenants,
    enrol: Callable[[SeededTenant], str],
    identify: Callable[[str], HubIdentity],
) -> None:
    """A client that ignores the batch size is a broken client, not a backlog."""
    identity = identify(enrol(tenants.alpha))
    too_many = [envelope(index) for index in range(1, ingest_module.MAX_ENVELOPES_PER_BATCH + 2)]
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        with pytest.raises(EnvelopeError):
            ingest_batch(session, identity, too_many, now=T0)


# =============================================================== the HTTP door


def test_the_endpoint_stores_a_batch_and_answers_with_counts(
    tenants: TwoTenants, enrol: Callable[[SeededTenant], str], api: TestClient
) -> None:
    """End to end, over HTTP, in the shape ``HttpsTransport`` posts."""
    credential = enrol(tenants.alpha)
    response = api.post(
        "/v1/ingest",
        json={"envelopes": [envelope(1), push(2, "Water on the utility floor")]},
        headers={"Authorization": f"Bearer {credential}"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["received"] == 2
    assert body["accepted"] == 2
    assert body["duplicates"] == 0
    assert body["alerts_opened"] == 1

    again = api.post(
        "/v1/ingest",
        json={"envelopes": [envelope(1), push(2, "Water on the utility floor")]},
        headers={"Authorization": f"Bearer {credential}"},
    )
    assert again.status_code == 200
    assert again.json()["duplicates"] == 2


def test_an_oversized_batch_is_refused_over_http(
    tenants: TwoTenants, enrol: Callable[[SeededTenant], str], api: TestClient
) -> None:
    """413 rather than a timeout: a permanent answer the hub backs off from."""
    credential = enrol(tenants.alpha)
    response = api.post(
        "/v1/ingest",
        json={
            "envelopes": [
                envelope(index)
                for index in range(1, ingest_module.MAX_ENVELOPES_PER_BATCH + 2)
            ]
        },
        headers={"Authorization": f"Bearer {credential}"},
    )
    assert response.status_code == 413


def test_ingest_without_a_credential_is_refused(api: TestClient) -> None:
    """No token, no tenant context, no rows. The failure mode is a 401."""
    assert api.post("/v1/ingest", json={"envelopes": []}).status_code == 401
    assert (
        api.post(
            "/v1/ingest",
            json={"envelopes": []},
            headers={"Authorization": "Bearer nonsense"},
        ).status_code
        == 401
    )
    assert (
        api.post(
            "/v1/ingest",
            json={"envelopes": []},
            headers={"Authorization": f"Bearer veyviz-hub.{uuid.uuid4()}.made-up"},
        ).status_code
        == 401
    )


def test_a_credential_relabelled_with_another_tenant_is_refused(
    tenants: TwoTenants, enrol: Callable[[SeededTenant], str], api: TestClient
) -> None:
    """The tenant in the credential is a routing hint, not a claim of identity.

    Rewriting it to another integrator's tenant id -- which is public, because
    ``tenant_branding`` publishes it to the login screen -- moves the lookup into
    that tenant's context, where the secret's hash matches nothing. The attempt
    reads no row belonging to either integrator.
    """
    credential = enrol(tenants.alpha)
    prefix, _tenant, secret = credential.split(".")
    relabelled = f"{prefix}.{tenants.beta.tenant_id}.{secret}"

    response = api.post(
        "/v1/ingest",
        json={"envelopes": [envelope(1)]},
        headers={"Authorization": f"Bearer {relabelled}"},
    )
    assert response.status_code == 401

    with db_module.tenant_session(tenants.beta.tenant_id) as session:
        assert _count(session, "events") == 0
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        assert _count(session, "events") == 0


def test_the_hub_credential_is_stored_only_as_a_hash(
    tenants: TwoTenants,
    enrol: Callable[[SeededTenant], str],
    platform_engine: Engine,
) -> None:
    """No secret in the database, and re-minting cuts the old credential off."""
    credential = enrol(tenants.alpha)
    with platform_engine.connect() as connection:
        stored = connection.execute(
            text("SELECT agent_token_hash FROM hubs WHERE id = :h"),
            {"h": tenants.alpha.hub_id},
        ).scalar_one()
    assert stored != credential
    assert credential.split(".")[2] not in str(stored)
    assert stored == ingest_module.credential_hash(credential)

    replacement = enrol(tenants.alpha)
    assert replacement != credential
    with pytest.raises(ingest_module.HubAuthError):
        with ingest_module.hub_session(credential):
            pass
    with ingest_module.hub_session(replacement) as context:
        assert context.identity.hub_id == tenants.alpha.hub_id


# ================================================================ isolation


def test_ingested_rows_are_isolated_between_tenants(
    tenants: TwoTenants,
    enrol: Callable[[SeededTenant], str],
    identify: Callable[[str], HubIdentity],
    raw_app_sql: Callable[..., List[tuple]],
    platform_engine: Engine,
) -> None:
    """Two integrators ingest; each reads one tenant's rows through raw SQL.

    Every statement below is an unfiltered ``SELECT * FROM <table>`` issued on a
    bare psycopg connection as ``veyviz_app`` -- exactly what an endpoint that
    forgot its tenant filter would emit. The new tables in
    ``050_events_alerts_heartbeat.sql`` have to hold the same line the tenancy
    tables do, or the licensing story has a hole in the part that carries the
    customer's alerts.
    """
    for tenant in (tenants.alpha, tenants.beta):
        identity = identify(enrol(tenant))
        with db_module.tenant_session(tenant.tenant_id) as session:
            ingest_batch(
                session,
                identity,
                [
                    push(1, f"{tenant.slug} leak"),
                    envelope(
                        2,
                        "guardian.visit_photo",
                        payload={"reference": f"s3://{tenant.slug}/clip-1.mp4"},
                    ),
                ],
                now=T0,
            )

    with platform_engine.connect() as connection:
        for table in ("events", "clips", "alerts", "alert_notifications", "hub_monitoring"):
            total = connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()
            assert total >= 2, f"both tenants should have rows in {table}, saw {total}"

    for statement in (
        "SELECT * FROM events",
        "SELECT * FROM clips",
        "SELECT * FROM alerts",
        "SELECT * FROM alert_notifications",
        "SELECT * FROM hub_monitoring",
    ):
        rows_a = raw_app_sql(statement, tenant=tenants.alpha.tenant_id)
        rows_b = raw_app_sql(statement, tenant=tenants.beta.tenant_id)
        assert rows_a, f"{statement!r} returned nothing for its own tenant"
        assert rows_a != rows_b
        assert len(rows_a) == len(rows_b)
        # And with no context at all: nothing, rather than everything.
        assert raw_app_sql(statement) == []

    # Named directly, by primary key, from the other tenant's context.
    beta_clip = raw_app_sql("SELECT id FROM clips", tenant=tenants.beta.tenant_id)[0][0]
    assert (
        raw_app_sql(
            "SELECT * FROM clips WHERE id = %s", (beta_clip,), tenant=tenants.alpha.tenant_id
        )
        == []
    )


def test_ingest_cannot_write_a_row_into_another_tenant(
    tenants: TwoTenants, raw_sql_as: Callable[..., psycopg.Connection]
) -> None:
    """``WITH CHECK`` refuses an event stamped with somebody else's tenant.

    Reading is the leak people think of; writing is the one that puts one
    integrator's alerts in another's console. Attempted as ``veyviz_app`` with
    raw SQL, because that is the only way to attempt it at all -- the application
    never names a tenant, it inserts ``veyviz_current_tenant()``.
    """
    connection = raw_sql_as("veyviz_app")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with connection.transaction():
            connection.execute(
                "SELECT set_config('veyviz.tenant_id', %s, true)",
                (str(tenants.alpha.tenant_id),),
            )
            connection.execute(
                "INSERT INTO events (tenant_id, hub_id, envelope_id, kind, dedupe_hash) "
                "VALUES (%s, %s, 1, 'planted', 'x')",
                (str(tenants.beta.tenant_id), str(tenants.beta.hub_id)),
            )


# ==================================================================== clips


def test_a_clip_envelope_stores_a_reference_once(
    tenants: TwoTenants,
    enrol: Callable[[SeededTenant], str],
    identify: Callable[[str], HubIdentity],
) -> None:
    """A caretaker's visit photo becomes a clip row pointing at the object store."""
    identity = identify(enrol(tenants.alpha))
    clip_envelope = envelope(
        1,
        "guardian.visit_photo",
        payload={"reference": "s3://veyviz-alpha/visits/2026-03-01.jpg", "who": "Sunitha"},
    )
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        outcome = ingest_batch(session, identity, [clip_envelope], now=T0)
        assert len(outcome.clip_ids) == 1
        row = session.execute(
            text("SELECT storage_ref, event_id, captured_at FROM clips")
        ).one()
        assert row.storage_ref == "s3://veyviz-alpha/visits/2026-03-01.jpg"
        assert row.event_id == outcome.event_ids[0]
        assert row.captured_at is not None

    # The same reference posted again -- a re-sent envelope, or a hub retrying
    # its upload notification -- is one clip, not two.
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        second = ingest_module.record_clip(
            session,
            identity,
            storage_ref="s3://veyviz-alpha/visits/2026-03-01.jpg",
        )
        assert second is None
        assert _count(session, "clips") == 1


def test_a_clip_is_a_reference_and_never_the_recording(
    tenants: TwoTenants, raw_app_sql: Callable[..., List[tuple]]
) -> None:
    """The database refuses an inline recording, so no code path can store one.

    Frames do not leave the house except as an object in the integrator's own
    storage. A ``data:`` URI in ``storage_ref`` would be a video in a Postgres
    row -- that rule broken by a column type rather than by a decision anybody
    made -- so the CHECK constraint says no, on every path including a script at
    a psql prompt.
    """
    with pytest.raises(psycopg.errors.CheckViolation):
        raw_app_sql(
            "INSERT INTO clips (tenant_id, hub_id, storage_ref) "
            "VALUES (veyviz_current_tenant(), %s, %s)",
            (str(tenants.alpha.hub_id), "data:video/mp4;base64,AAAAIGZ0eXBpc29t"),
            tenant=tenants.alpha.tenant_id,
        )


def test_the_clip_endpoint_registers_an_upload(
    tenants: TwoTenants, enrol: Callable[[SeededTenant], str], api: TestClient
) -> None:
    """The hub uploads to the bucket and tells us where it put it."""
    credential = enrol(tenants.alpha)
    response = api.post(
        "/v1/clips",
        json={
            "storage_ref": "s3://veyviz-alpha/clips/gate-2026-03-01T08-00.mp4",
            "media_type": "video/mp4",
            "byte_size": 4_194_304,
            "duration_s": 12.5,
        },
        headers={"Authorization": f"Bearer {credential}"},
    )
    assert response.status_code == 200
    assert response.json()["stored"] is True

    duplicate = api.post(
        "/v1/clips",
        json={"storage_ref": "s3://veyviz-alpha/clips/gate-2026-03-01T08-00.mp4"},
        headers={"Authorization": f"Bearer {credential}"},
    )
    assert duplicate.json()["stored"] is False


# ================================================== routing what came in


def test_a_pushed_notification_becomes_an_alert_the_hub_already_tiered(
    tenants: TwoTenants,
    enrol: Callable[[SeededTenant], str],
    identify: Callable[[str], HubIdentity],
    notifier: alerts_module.MemoryNotifier,
) -> None:
    """The hub's tier is translated, not revisited.

    ``notify.py`` is emphatic that nothing second-guesses the decision to push,
    and that applies across the wire: a SAFETY notification the hub chose to send
    becomes a ``safety`` alert here, and a financial one becomes ``info``.
    """
    identity = identify(enrol(tenants.alpha))
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        ingest_batch(
            session,
            identity,
            [
                push(1, "Water on the utility floor", tier="safety"),
                push(2, "Bill is running high", tier="financial"),
                envelope(3, "alert.raised", payload={"severity": "critical", "message": "Gate stuck"}),
            ],
            now=T0,
            notifier=notifier,
        )
        rows = session.execute(
            text("SELECT kind, severity, summary FROM alerts ORDER BY severity")
        ).all()

    stored = {row.severity: (row.kind, row.summary) for row in rows}
    assert stored["safety"][0] == "water_leak"
    assert stored["safety"][1] == "Water on the utility floor"
    assert stored["info"][1] == "Bill is running high"
    assert stored["critical"][1] == "Gate stuck"
    assert len(notifier.delivered) == 3


def test_telemetry_is_stored_and_nobody_is_woken_up(
    tenants: TwoTenants,
    enrol: Callable[[SeededTenant], str],
    identify: Callable[[str], HubIdentity],
    notifier: alerts_module.MemoryNotifier,
) -> None:
    """A power sample is history, not an alert. Nothing rings."""
    identity = identify(enrol(tenants.alpha))
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        outcome = ingest_batch(
            session,
            identity,
            [envelope(index) for index in range(1, 21)],
            now=T0,
            notifier=notifier,
        )
        assert outcome.accepted == 20
        assert outcome.alert_ids == ()
        assert _count(session, "alerts") == 0
    assert notifier.delivered == []


# ======================================================= control never returns


#: The vocabulary of actuation. If any of these appears as a called function, an
#: attribute or a route path in the cloud API, something is being switched from
#: the wrong side of the wire.
FORBIDDEN_NAMES = frozenset(
    {
        "actuate",
        "close_relay",
        "command",
        "open_relay",
        "press",
        "send_command",
        "set_relay",
        "set_state",
        "switch",
        "toggle",
        "turn_off",
        "turn_on",
    }
)

CLOUD_API_MODULES = ("ingest.py", "alerts.py", "heartbeat.py")


def test_no_endpoint_in_this_service_can_actuate_a_load() -> None:
    """Read our own source and refuse the vocabulary of control.

    The mirror of ``hub/tests/test_cloud.py::test_cloud_cannot_actuate``, which
    walks the hub's outbound module and proves it never calls ``agent.command``.
    This walks the cloud's inbound modules and proves the same promise from the
    other end: there is no call, no attribute and no route path here that
    switches anything. A rule enforced by reading the AST survives a refactor;
    one enforced by a docstring does not.
    """
    root = Path(__file__).resolve().parent.parent / "api"
    for name in CLOUD_API_MODULES:
        tree = ast.parse((root / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                called = (
                    func.attr
                    if isinstance(func, ast.Attribute)
                    else func.id if isinstance(func, ast.Name) else ""
                )
                assert called not in FORBIDDEN_NAMES, f"{name} calls {called}()"
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                assert node.name not in FORBIDDEN_NAMES, f"{name} defines {node.name}()"

    # And the routes themselves: no path anywhere in the API names a device, a
    # load or a command, because there is no endpoint that could take one.
    application = FastAPI()
    for module in (ingest_module, alerts_module, heartbeat_module):
        application.include_router(module.router)
    paths = set(application.openapi()["paths"])
    assert paths, "no routes were mounted, so this test proves nothing"
    for path in paths:
        lowered = path.lower()
        for word in ("command", "control", "switch", "relay", "actuate", "device", "load"):
            assert word not in lowered, f"{path} looks like a control path"


def test_the_ingest_receipt_carries_nothing_a_hub_could_obey(
    tenants: TwoTenants, enrol: Callable[[SeededTenant], str], api: TestClient
) -> None:
    """Every field in the response is a count of something already done.

    The hub discards this body -- it has no receive side at all -- but the
    guard is here anyway, because the way a cloud control path gets built is one
    "just this once" field in a response somebody was already returning.
    """
    credential = enrol(tenants.alpha)
    body = api.post(
        "/v1/ingest",
        json={"envelopes": [envelope(1)]},
        headers={"Authorization": f"Bearer {credential}"},
    ).json()
    assert set(body) == {
        "received",
        "accepted",
        "duplicates",
        "rejected",
        "alerts_opened",
        "clips_recorded",
    }
    for key, value in body.items():
        assert isinstance(value, (int, list)), f"{key} is not a count or a list"
