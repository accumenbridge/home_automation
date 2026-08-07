"""Alert routing and the escalation chain, against real policies and real time.

The chain is the part of this service a customer's safety actually rests on, so
the tests are written around the ways it fails quietly: a second alert for a
condition somebody already acknowledged, a step that fires after the alert was
handled, a chain nobody configured, and a chain that still contains the phone
number of a guest whose weekend ended on Sunday.

Every instant is passed in rather than waited for. The cloud is allowed to read
the clock -- unlike ``sim/`` and ``hub/`` -- but a test that slept for five
minutes to watch the second step fire is a test nobody runs.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterator, List, Optional

import psycopg
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from cloud import db as db_module
from cloud.api import alerts as alerts_module
from cloud.api import auth
from cloud.api.alerts import (
    MemoryNotifier,
    acknowledge_alert,
    dispatch_due,
    escalation_chain_for,
    notifications_for,
    open_alert,
    resolve_alert,
    set_escalation_chain,
)
from cloud.models import Role, RoleAssignment, ScopeType, User

from cloud.tests.conftest import SeededTenant, TwoTenants  # noqa: F401  (typing)

T0 = datetime(2026, 3, 1, 2, 0, tzinfo=timezone.utc)


# ------------------------------------------------------------------ helpers


@pytest.fixture()
def notifier() -> MemoryNotifier:
    return MemoryNotifier()


@pytest.fixture()
def add_person() -> Callable[..., uuid.UUID]:
    """``add_person(tenant, role=...)`` -> a user id, seeded as the superuser.

    Seeding goes through the platform role for the same reason ``conftest`` does
    it that way: creating people is provisioning, and using the app role to seed
    would make the fixture depend on the thing under test.
    """

    def _add(
        tenant: SeededTenant,
        *,
        role: Role = Role.FAMILY,
        display_name: str = "Family Member",
        phone: Optional[str] = "+91-98470-00000",
        email: Optional[str] = None,
        scope_type: ScopeType = ScopeType.TENANT,
        scope_id: Optional[uuid.UUID] = None,
        valid_from: Optional[datetime] = None,
        valid_until: Optional[datetime] = None,
        revoked: bool = False,
    ) -> uuid.UUID:
        now = datetime.now(timezone.utc)
        with db_module.platform_session() as session:
            person = User(
                tenant_id=tenant.tenant_id,
                email=email or f"{uuid.uuid4().hex[:8]}@{tenant.slug}.example",
                display_name=display_name,
                phone=phone,
            )
            session.add(person)
            session.flush()
            session.add(
                RoleAssignment(
                    tenant_id=tenant.tenant_id,
                    user_id=person.id,
                    role=role,
                    scope_type=scope_type,
                    scope_id=scope_id,
                    valid_from=valid_from or (now - timedelta(days=1)),
                    valid_until=valid_until,
                    revoked_at=now if revoked else None,
                )
            )
            session.flush()
            return person.id

    return _add


@pytest.fixture()
def principal_holder() -> Dict[str, Optional[auth.Principal]]:
    return {"principal": None}


@pytest.fixture()
def as_person() -> Callable[..., auth.Principal]:
    """``as_person(tenant, user_id)`` -> the real Principal that user resolves to.

    Built through ``cloud.api.auth.load_principal`` rather than by hand, so the
    caller in these tests carries the grants the database actually says they
    hold -- including the window logic that would deny an expired one.
    """

    def _load(tenant: SeededTenant, user_id: uuid.UUID) -> auth.Principal:
        with db_module.tenant_session(tenant.tenant_id) as session:
            principal = auth.load_principal(session, user_id)
        assert principal is not None, "the seeded user holds no live grant"
        return principal

    return _load


@pytest.fixture()
def api(principal_holder: Dict[str, Optional[auth.Principal]]) -> Iterator[TestClient]:
    """The app-facing alert routes.

    Identity comes from ``cloud.api.auth.current_principal`` in production. It is
    overridden here so these tests are about this module rather than about token
    signing -- which ``test_auth.py`` covers -- while the shape of the contract is
    unchanged: no principal means 401, and the tenant of every query comes from
    the principal and from nothing the client sent.
    """
    application = FastAPI()
    application.include_router(alerts_module.router)

    def _principal() -> auth.Principal:
        principal = principal_holder["principal"]
        if principal is None:
            raise HTTPException(status_code=401, detail="a bearer token is required")
        return principal

    application.dependency_overrides[auth.current_principal] = _principal
    with TestClient(application) as client:
        yield client


def _open(session: Session, tenant: SeededTenant, **overrides: Any) -> Any:
    """A leak alert on the tenant's hub, with sensible defaults."""
    kwargs: Dict[str, Any] = {
        "hub_id": tenant.hub_id,
        "kind": "water_leak",
        "summary": "Water on the utility floor",
        "severity": "safety",
        "now": T0,
    }
    kwargs.update(overrides)
    return open_alert(session, **kwargs)


# ================================================ the chain, and what it does


def test_an_alert_materialises_its_whole_chain_when_it_opens(
    tenants: TwoTenants, add_person: Callable[..., uuid.UUID]
) -> None:
    """One row per step, each with the time it comes due. Nothing in a timer.

    A chain that lived in a scheduler would stop at the next deploy and nobody
    would find out until an alert went unescalated. These rows are in the
    database with their due times before the first notification is sent.
    """
    daughter = add_person(tenants.alpha, display_name="Daughter")
    neighbour = add_person(tenants.alpha, display_name="Neighbour")

    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        set_escalation_chain(
            session,
            [
                {"user_id": daughter, "after_s": 0, "channel": "push", "is_customer": True},
                {"user_id": neighbour, "after_s": 300, "channel": "sms", "is_customer": True},
                {"contact": "+91-484-000-0000", "after_s": 900, "channel": "voice"},
            ],
            site_id=tenants.alpha.site_id,
        )
        record = _open(session, tenants.alpha)
        assert record.created is True
        assert record.notifications == 3

        chain = notifications_for(session, record.id)

    assert [step["position"] for step in chain] == [1, 2, 3]
    assert [step["due_at"] for step in chain] == [
        T0,
        T0 + timedelta(seconds=300),
        T0 + timedelta(seconds=900),
    ]
    assert [step["state"] for step in chain] == ["pending"] * 3
    # The third step is the integrator's own on-call number, not the customer.
    assert [step["to_customer"] for step in chain] == [True, True, False]
    # An SMS step carries the address it will use, snapshotted at open time.
    assert chain[1]["contact"] == "+91-98470-00000"


def test_the_next_person_is_called_only_because_the_first_did_not_answer(
    tenants: TwoTenants, add_person: Callable[..., uuid.UUID], notifier: MemoryNotifier
) -> None:
    """The whole meaning of escalation, in one test.

    Step one at 02:00. Nobody acknowledges, so step two goes at 02:05. The
    daughter acknowledges at 02:06, and the neighbour's 02:15 call never happens
    -- which is the difference between a system people keep switched on and one
    that wakes a neighbour every time a cat walks past a sensor.
    """
    daughter = add_person(tenants.alpha, display_name="Daughter")
    neighbour = add_person(tenants.alpha, display_name="Neighbour")

    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        set_escalation_chain(
            session,
            [
                {"user_id": daughter, "after_s": 0, "is_customer": True},
                {"user_id": neighbour, "after_s": 300, "channel": "sms", "is_customer": True},
                {"contact": "+91-484-000-0000", "after_s": 900, "channel": "voice"},
            ],
            site_id=tenants.alpha.site_id,
        )
        record = _open(session, tenants.alpha)

        first = dispatch_due(session, now=T0, notifier=notifier)
        assert [delivery.user_id for delivery in first] == [daughter]

        # Nothing else is due yet: the second step is five minutes away.
        assert dispatch_due(session, now=T0 + timedelta(seconds=60), notifier=notifier) == []

        second = dispatch_due(session, now=T0 + timedelta(seconds=300), notifier=notifier)
        assert [delivery.user_id for delivery in second] == [neighbour]

        assert acknowledge_alert(
            session, record.id, user_id=daughter, now=T0 + timedelta(seconds=360)
        )

        # The third step's time comes and goes with nobody called.
        assert dispatch_due(session, now=T0 + timedelta(seconds=900), notifier=notifier) == []
        states = [step["state"] for step in notifications_for(session, record.id)]

    assert states == ["sent", "sent", "cancelled"]
    assert len(notifier.delivered) == 2


def test_acknowledging_twice_is_not_an_error(
    tenants: TwoTenants, add_person: Callable[..., uuid.UUID]
) -> None:
    """Two family members tapping the same notification is normal."""
    add_person(tenants.alpha, role=Role.OWNER, display_name="Second Owner")
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        record = _open(session, tenants.alpha)
        assert acknowledge_alert(session, record.id, now=T0) is True
        assert acknowledge_alert(session, record.id, now=T0) is False
        with pytest.raises(alerts_module.UnknownAlert):
            acknowledge_alert(session, uuid.uuid4())


def test_a_live_condition_does_not_open_a_second_alert(
    tenants: TwoTenants, notifier: MemoryNotifier
) -> None:
    """The alert-storm guard, enforced by a partial unique index.

    A condition that keeps being true keeps being reported. Opening an alert per
    report would ring the customer's phone every few minutes for a fault they
    already know about, and the reliable outcome of that is a muted app.
    """
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        first = _open(session, tenants.alpha, dedupe_key="water_leak:utility")
        again = _open(
            session,
            tenants.alpha,
            dedupe_key="water_leak:utility",
            now=T0 + timedelta(minutes=5),
        )
        assert first.created is True
        assert again.created is False
        assert again.id == first.id

        # Acknowledged is still live: an acknowledged fault must not re-alert.
        acknowledge_alert(session, first.id, now=T0 + timedelta(minutes=6))
        third = _open(
            session,
            tenants.alpha,
            dedupe_key="water_leak:utility",
            now=T0 + timedelta(minutes=7),
        )
        assert third.created is False

        # Once resolved, the same condition happening again is genuinely new.
        resolve_alert(session, first.id, resolution="plumber came", now=T0 + timedelta(hours=2))
        fourth = _open(
            session,
            tenants.alpha,
            dedupe_key="water_leak:utility",
            now=T0 + timedelta(hours=3),
        )
        assert fourth.created is True
        assert fourth.id != first.id
        assert session.execute(text("SELECT count(*) FROM alerts")).scalar_one() == 2


# ============================================ the chain nobody configured


def test_a_house_with_no_configured_chain_still_reaches_its_customer(
    tenants: TwoTenants, add_person: Callable[..., uuid.UUID], notifier: MemoryNotifier
) -> None:
    """No escalation steps anywhere, and the owner is still told.

    The dangerous answer to "nobody configured a chain" is silence, because it
    looks exactly like everything being fine. The fallback asks the database who
    the customer is -- the owner and family grants that cover this hub -- so a
    site that was commissioned in a hurry still alerts the people who live there.
    """
    spouse = add_person(tenants.alpha, role=Role.FAMILY, display_name="Spouse")

    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        assert session.execute(
            text("SELECT count(*) FROM escalation_steps")
        ).scalar_one() == 0

        chain = escalation_chain_for(session, hub_id=tenants.alpha.hub_id, severity="safety")
        assert [step.user_id for step in chain] == [tenants.alpha.owner_user_id, spouse]
        assert all(step.to_customer for step in chain)
        # The owner first and immediately; the spouse five minutes later.
        assert [step.after_s for step in chain] == [0, alerts_module.FALLBACK_STEP_INTERVAL_S]

        record = _open(session, tenants.alpha)
        delivered = dispatch_due(session, now=T0, notifier=notifier)

    assert [delivery.user_id for delivery in delivered] == [tenants.alpha.owner_user_id]
    assert notifier.to_customer() == delivered
    assert record.notifications == 2


def test_a_grant_that_has_closed_is_not_in_the_chain(
    tenants: TwoTenants, add_person: Callable[..., uuid.UUID]
) -> None:
    """An ex-tenant's phone does not ring, and no code here checks a date.

    The fallback chain is a join through ``role_assignments``, whose policy hides
    any grant whose window has closed or been revoked. So the time limit on a
    guest -- or on a family member who moved out -- is enforced by the same
    mechanism that enforces the tenant boundary, at the instant the clock passes
    ``valid_until``, with no sweeper that might not have run.
    """
    now = datetime.now(timezone.utc)
    moved_out = add_person(
        tenants.alpha,
        role=Role.FAMILY,
        display_name="Moved Out",
        valid_from=now - timedelta(days=30),
        valid_until=now - timedelta(days=1),
    )
    revoked = add_person(
        tenants.alpha, role=Role.FAMILY, display_name="Revoked", revoked=True
    )
    still_here = add_person(tenants.alpha, role=Role.FAMILY, display_name="Still Here")

    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        chain = escalation_chain_for(session, hub_id=tenants.alpha.hub_id, severity="safety")
    in_chain = {step.user_id for step in chain}

    assert still_here in in_chain
    assert tenants.alpha.owner_user_id in in_chain
    assert moved_out not in in_chain, "an expired grant was still in the chain"
    assert revoked not in in_chain, "a revoked grant was still in the chain"


def test_a_caretaker_is_not_treated_as_the_customer(
    tenants: TwoTenants, add_person: Callable[..., uuid.UUID]
) -> None:
    """Paid help is told about duties, not about the integrator's monitoring.

    The heartbeat promise was made to the person who bought the system, and
    quietly widening "the customer" to everybody with a grant is how a
    caretaker's phone ends up carrying a family's safety alerts.
    """
    caretaker = add_person(tenants.alpha, role=Role.CARETAKER, display_name="Caretaker")
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        chain = escalation_chain_for(session, hub_id=tenants.alpha.hub_id)
    assert caretaker not in {step.user_id for step in chain}


def test_a_site_chain_overrides_the_tenant_default(
    tenants: TwoTenants, add_person: Callable[..., uuid.UUID]
) -> None:
    """Most specific wins: the house's own chain, else the integrator's default."""
    on_call = add_person(tenants.alpha, role=Role.TECHNICIAN, display_name="On Call")
    householder = add_person(tenants.alpha, role=Role.FAMILY, display_name="Householder")

    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        set_escalation_chain(session, [{"user_id": on_call, "channel": "sms"}])
        default_chain = escalation_chain_for(session, hub_id=tenants.alpha.hub_id)
        assert [step.user_id for step in default_chain] == [on_call]

        set_escalation_chain(
            session,
            [{"user_id": householder, "is_customer": True}],
            site_id=tenants.alpha.site_id,
        )
        site_chain = escalation_chain_for(session, hub_id=tenants.alpha.hub_id)

    assert [step.user_id for step in site_chain] == [householder]


def test_min_severity_keeps_the_on_call_number_out_of_a_fridge_alert(
    tenants: TwoTenants, add_person: Callable[..., uuid.UUID], notifier: MemoryNotifier
) -> None:
    """A step can say which alerts are worth waking it for."""
    householder = add_person(tenants.alpha, role=Role.FAMILY, display_name="Householder")
    on_call = add_person(tenants.alpha, role=Role.TECHNICIAN, display_name="On Call")

    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        set_escalation_chain(
            session,
            [
                {"user_id": householder, "min_severity": "info", "is_customer": True},
                {"user_id": on_call, "min_severity": "safety", "channel": "voice"},
            ],
            site_id=tenants.alpha.site_id,
        )
        fridge = escalation_chain_for(session, hub_id=tenants.alpha.hub_id, severity="info")
        leak = escalation_chain_for(session, hub_id=tenants.alpha.hub_id, severity="safety")

    assert [step.user_id for step in fridge] == [householder]
    assert [step.user_id for step in leak] == [householder, on_call]


# ============================================================ when sending fails


def test_a_gateway_failure_is_retried_and_never_stops_the_chain(
    tenants: TwoTenants, add_person: Callable[..., uuid.UUID]
) -> None:
    """The SMS gateway is down, so the next person is called anyway.

    From the customer's side "the gateway was down" and "nobody picked up" are
    the same event, and both have to reach the next step. The failed row is
    retried a bounded number of times and then recorded as failed -- recorded,
    not forgotten, because "why was I not told" is answered from this table.
    """
    first = add_person(tenants.alpha, display_name="First")
    second = add_person(tenants.alpha, display_name="Second")
    broken = MemoryNotifier(accepting=False)

    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        set_escalation_chain(
            session,
            [
                {"user_id": first, "after_s": 0, "channel": "sms", "is_customer": True},
                {"user_id": second, "after_s": 300, "channel": "sms", "is_customer": True},
            ],
            site_id=tenants.alpha.site_id,
        )
        record = _open(session, tenants.alpha)

        for attempt in range(alerts_module.MAX_DELIVERY_ATTEMPTS):
            moment = T0 + timedelta(seconds=attempt * alerts_module.DELIVERY_RETRY_AFTER_S)
            assert dispatch_due(session, now=moment, notifier=broken) == []

        chain = notifications_for(session, record.id)
        assert chain[0]["state"] == "failed"
        assert chain[0]["attempts"] == alerts_module.MAX_DELIVERY_ATTEMPTS
        assert chain[0]["last_error"]

        # The gateway comes back before the second step is due.
        working = MemoryNotifier()
        delivered = dispatch_due(session, now=T0 + timedelta(seconds=300), notifier=working)
        assert [delivery.user_id for delivery in delivered] == [second]


def test_a_gateway_that_raises_does_not_break_the_dispatcher(
    tenants: TwoTenants, add_person: Callable[..., uuid.UUID]
) -> None:
    """A client library that throws on a 502 must not take the chain with it."""

    class ExplodingNotifier:
        def deliver(self, delivery: alerts_module.Delivery) -> bool:
            raise RuntimeError("the gateway's client library threw")

    person = add_person(tenants.alpha, display_name="Only Contact")
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        set_escalation_chain(
            session,
            [{"user_id": person, "channel": "sms", "is_customer": True}],
            site_id=tenants.alpha.site_id,
        )
        record = _open(session, tenants.alpha)
        assert dispatch_due(session, now=T0, notifier=ExplodingNotifier()) == []
        chain = notifications_for(session, record.id)
    assert chain[0]["state"] == "pending"
    assert "RuntimeError" in chain[0]["last_error"]


# ==================================================================== isolation


def test_alerts_and_chains_are_isolated_between_tenants(
    tenants: TwoTenants,
    add_person: Callable[..., uuid.UUID],
    raw_app_sql: Callable[..., List[tuple]],
    platform_engine: Engine,
) -> None:
    """Unfiltered raw SQL as ``veyviz_app``: each tenant sees only its own.

    An alert carries the summary of what went wrong inside somebody's house and
    the phone numbers of their family. If any table in this subsystem leaked
    across the boundary, it would leak exactly the rows an integrator would most
    mind their competitor reading.
    """
    for tenant in (tenants.alpha, tenants.beta):
        person = add_person(tenant, display_name=f"{tenant.slug} contact")
        with db_module.tenant_session(tenant.tenant_id) as session:
            set_escalation_chain(
                session,
                [{"user_id": person, "is_customer": True}],
                site_id=tenant.site_id,
            )
            _open(session, tenant, summary=f"{tenant.slug} leak")

    with platform_engine.connect() as connection:
        for table in ("alerts", "escalation_steps", "alert_notifications"):
            assert connection.execute(
                text(f"SELECT count(*) FROM {table}")
            ).scalar_one() == 2

    for statement in (
        "SELECT * FROM alerts",
        "SELECT * FROM escalation_steps",
        "SELECT * FROM alert_notifications",
    ):
        rows_a = raw_app_sql(statement, tenant=tenants.alpha.tenant_id)
        rows_b = raw_app_sql(statement, tenant=tenants.beta.tenant_id)
        assert len(rows_a) == 1, f"{statement!r} leaked {len(rows_a)} rows"
        assert len(rows_b) == 1
        assert rows_a != rows_b
        assert raw_app_sql(statement) == []

    beta_alert = raw_app_sql("SELECT id FROM alerts", tenant=tenants.beta.tenant_id)[0][0]
    assert (
        raw_app_sql(
            "SELECT * FROM alerts WHERE id = %s",
            (beta_alert,),
            tenant=tenants.alpha.tenant_id,
        )
        == []
    )
    # Nor can one tenant acknowledge another's alert: the UPDATE finds no row.
    assert (
        raw_app_sql(
            "UPDATE alerts SET status = 'acknowledged', acknowledged_at = now() "
            "WHERE id = %s RETURNING id",
            (beta_alert,),
            tenant=tenants.alpha.tenant_id,
        )
        == []
    )


def test_an_alert_cannot_be_hung_on_another_tenants_hub(
    tenants: TwoTenants, add_person: Callable[..., uuid.UUID]
) -> None:
    """Holding another integrator's hub id buys nothing.

    The lookup that would have to succeed first is itself tenant-scoped, so a
    real, valid, correctly-spelled hub id from another tenant is indistinguishable
    from one somebody invented.
    """
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        with pytest.raises(alerts_module.UnknownHub):
            _open(session, tenants.alpha, hub_id=tenants.beta.hub_id)
        with pytest.raises(alerts_module.UnknownHub):
            _open(session, tenants.alpha, hub_id=uuid.uuid4())


def test_a_chain_cannot_name_a_person_from_another_tenant(
    tenants: TwoTenants, raw_sql_as: Callable[..., psycopg.Connection]
) -> None:
    """Composite foreign keys make a cross-tenant escalation step unrepresentable.

    Attempted from the superuser connection, which bypasses every policy: this is
    a structural constraint rather than a security policy, so it also holds on
    the paths RLS deliberately does not cover -- a restore, a migration, somebody
    at a psql prompt fixing an incident at 3am.
    """
    connection = raw_sql_as("postgres")
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        with connection.transaction():
            connection.execute(
                "INSERT INTO escalation_steps (tenant_id, site_id, position, user_id) "
                "VALUES (%s, %s, 1, %s)",
                (
                    str(tenants.alpha.tenant_id),
                    str(tenants.alpha.site_id),
                    str(tenants.beta.owner_user_id),
                ),
            )


# ====================================================================== the API


def test_the_app_reads_and_acknowledges_its_own_tenants_alerts(
    tenants: TwoTenants,
    add_person: Callable[..., uuid.UUID],
    principal_holder: Dict[str, Optional[auth.Principal]],
    as_person: Callable[..., auth.Principal],
    api: TestClient,
) -> None:
    """Read, acknowledge, and never see the other integrator's rows."""
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        alpha_alert = _open(session, tenants.alpha, summary="Water on the utility floor")
    with db_module.tenant_session(tenants.beta.tenant_id) as session:
        beta_alert = _open(session, tenants.beta, summary="Beta's own problem")

    principal_holder["principal"] = as_person(
        tenants.alpha, tenants.alpha.owner_user_id
    )
    listing = api.get("/v1/alerts")
    assert listing.status_code == 200
    body = listing.json()
    assert [item["summary"] for item in body] == ["Water on the utility floor"]

    acknowledged = api.post(
        f"/v1/alerts/{alpha_alert.id}/acknowledge",
        json={"note": "on my way, the stopcock is off"},
    )
    assert acknowledged.status_code == 200
    body = acknowledged.json()
    assert body["status"] == "acknowledged"
    # The note is a note. "I am on my way" is not a statement that the leak has
    # been dealt with, so it does not become the alert's resolution.
    assert body["detail"]["acknowledgement_note"] == "on my way, the stopcock is off"
    assert body["resolved_at"] is None

    # Beta's alert, named by its real id, from alpha's session: not found.
    assert api.post(f"/v1/alerts/{beta_alert.id}/acknowledge", json={}).status_code == 404
    assert api.get(f"/v1/alerts?hub_id={tenants.beta.hub_id}").json() == []


def test_the_alert_api_refuses_a_request_with_no_principal(
    tenants: TwoTenants,
    principal_holder: Dict[str, Optional[auth.Principal]],
    api: TestClient,
) -> None:
    """No authenticated principal, no tenant, no rows -- and a 401, not a blank list.

    Returning an empty list would be worse: an authentication bug would then look
    like a customer with nothing to worry about.
    """
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        _open(session, tenants.alpha)
    principal_holder["principal"] = None
    assert api.get("/v1/alerts").status_code == 401


def test_the_severity_ordering_is_what_the_steps_compare_against() -> None:
    """A small, load-bearing piece of arithmetic, stated once."""
    assert alerts_module.SEVERITIES == ("info", "warning", "safety", "critical")
    assert alerts_module.severity_at_least("critical", "safety")
    assert alerts_module.severity_at_least("safety", "safety")
    assert not alerts_module.severity_at_least("warning", "safety")
    with pytest.raises(ValueError):
        with db_module.tenant_session(uuid.uuid4()) as session:
            open_alert(
                session,
                hub_id=uuid.uuid4(),
                kind="x",
                summary="x",
                severity="apocalyptic",
            )
