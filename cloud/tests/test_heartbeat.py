"""The heartbeat: the customer is told when Veyviz stops hearing from their house.

``test_heartbeat_miss_two_notifies_customer`` is the test this file exists for.
Everything else around it guards the ways the promise fails *quietly*:

* the alert fires on a jittery network and the customer learns to ignore it,
* the alert fires every sweep for a week and the customer mutes the app,
* the hub comes back and nobody says so, leaving a customer who still believes
  their house is unwatched,
* the alert fires about a house that is talking to us right now, because a
  backlog's payload timestamps were mistaken for its liveness.

Time is passed in, never waited for. A test that slept for two five-minute
intervals to watch an alert fire is a test that gets skipped, and a skipped test
of this rule is the rule not being enforced at all.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterator, List, Optional

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine

from cloud import db as db_module
from cloud.api import alerts as alerts_module
from cloud.api import auth
from cloud.api import heartbeat as heartbeat_module
from cloud.api import ingest as ingest_module
from cloud.api.alerts import MemoryNotifier
from cloud.api.heartbeat import (
    MISSED_CHECKINS_BEFORE_ALERT,
    MONITORING_DOWN_KIND,
    monitoring_states,
    record_checkin,
    sweep,
    sweep_every_tenant,
)

from cloud.tests.conftest import SeededTenant, TwoTenants  # noqa: F401  (typing)

#: The hub's declared cadence, from the seeding fixture.
INTERVAL_S = 300

T0 = datetime(2026, 3, 1, 8, 0, tzinfo=timezone.utc)
ONE_MISS = T0 + timedelta(seconds=INTERVAL_S + 1)
TWO_MISSES = T0 + timedelta(seconds=2 * INTERVAL_S + 1)


# ------------------------------------------------------------------ helpers


@pytest.fixture()
def notifier() -> MemoryNotifier:
    return MemoryNotifier()


@pytest.fixture()
def enrol() -> Callable[..., str]:
    """``enrol(tenant)`` -> a hub credential, with ``enrolled_at`` pinned to T0."""

    def _enrol(tenant: SeededTenant, *, now: datetime = T0) -> str:
        with db_module.tenant_session(tenant.tenant_id) as session:
            return ingest_module.mint_hub_credential(session, tenant.hub_id, now=now)

    return _enrol


@pytest.fixture()
def check_in() -> Callable[..., heartbeat_module.CheckIn]:
    """``check_in(tenant, at=...)`` -> the hub said hello at that instant."""

    def _check_in(
        tenant: SeededTenant,
        *,
        at: datetime = T0,
        heartbeats: int = 1,
        notifier: Optional[MemoryNotifier] = None,
    ) -> heartbeat_module.CheckIn:
        with db_module.tenant_session(tenant.tenant_id) as session:
            return record_checkin(
                session,
                hub_id=tenant.hub_id,
                at=at,
                heartbeats=heartbeats,
                notifier=notifier,
            )

    return _check_in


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
    """Both halves: the hub's check-in door and the customer's monitoring page.

    Identity comes from ``cloud.api.auth.current_principal`` in production. It is
    overridden here so these tests are about this module rather than about token
    signing -- which ``test_auth.py`` covers -- while the shape of the contract is
    unchanged: no principal means 401, and the tenant of every query comes from
    the principal and from nothing the client sent.
    """
    application = FastAPI()
    application.include_router(heartbeat_module.router)

    def _principal() -> auth.Principal:
        principal = principal_holder["principal"]
        if principal is None:
            raise HTTPException(status_code=401, detail="a bearer token is required")
        return principal

    application.dependency_overrides[auth.current_principal] = _principal
    with TestClient(application) as client:
        yield client


def _sweep(
    tenant: SeededTenant, *, now: datetime, notifier: Optional[MemoryNotifier] = None
) -> heartbeat_module.SweepResult:
    with db_module.tenant_session(tenant.tenant_id) as session:
        return sweep(session, now=now, notifier=notifier)


def _alerts(tenant: SeededTenant) -> List[Any]:
    with db_module.tenant_session(tenant.tenant_id) as session:
        return alerts_module.list_alerts(session, include_resolved=True)


# ======================================================= THE MANDATORY TEST


def test_heartbeat_miss_two_notifies_customer(
    tenants: TwoTenants,
    enrol: Callable[..., str],
    check_in: Callable[..., heartbeat_module.CheckIn],
    notifier: MemoryNotifier,
) -> None:
    """Two missed check-ins, and the CUSTOMER is told that monitoring is down.

    The hub checks in at 08:00 on its declared five-minute cadence and is never
    heard from again. At 08:05 the sweep finds one missed interval and says
    nothing -- one miss is a lost packet or a router rebooting, and a product
    that alerts on it is a product people mute. At 08:10 the second interval has
    passed with silence, and that is the moment the promise is at risk: from here
    on, everything this service would have told the customer about their house is
    not arriving, and the calm dashboard they are looking at means nothing.

    So the alert is raised, and it is raised *to the customer* -- the person who
    was told their house was being watched -- and not merely into a fleet console
    the integrator reads on Monday.
    """
    enrol(tenants.alpha)
    check_in(tenants.alpha, at=T0)

    # 08:05 -- one interval of silence. Nothing is said.
    quiet = _sweep(tenants.alpha, now=ONE_MISS, notifier=notifier)
    assert quiet.went_down == ()
    assert notifier.delivered == []
    assert _alerts(tenants.alpha) == []

    # 08:10 -- the second missed check-in.
    raised = _sweep(tenants.alpha, now=TWO_MISSES, notifier=notifier)
    assert raised.went_down == (tenants.alpha.hub_id,)

    alerts = _alerts(tenants.alpha)
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.kind == MONITORING_DOWN_KIND
    assert alert.severity == heartbeat_module.MONITORING_DOWN_SEVERITY
    assert alert.detail["missed_checkins"] >= MISSED_CHECKINS_BEFORE_ALERT

    # The customer was told, and told in words that say what has actually
    # stopped: not "hub offline", which reads as an infrastructure detail.
    told = notifier.to_customer()
    assert len(told) == 1, f"expected exactly one customer notification, got {told!r}"
    delivery = told[0]
    assert delivery.user_id == tenants.alpha.owner_user_id
    assert delivery.to_customer is True
    assert "monitoring is down" in delivery.summary.lower()
    assert "will not reach you" in delivery.summary.lower()

    # And it is recorded as sent, on the alert, where a support call can find it.
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        chain = alerts_module.notifications_for(session, alert.id)
        state = monitoring_states(session)[0]
    assert chain[0]["state"] == "sent"
    assert chain[0]["to_customer"] is True
    assert state.monitoring_down is True
    assert state.down_since == TWO_MISSES
    assert state.alert_id == alert.id


# =============================================== not crying wolf, not going quiet


def test_a_single_missed_check_in_is_not_an_alert(
    tenants: TwoTenants,
    enrol: Callable[..., str],
    check_in: Callable[..., heartbeat_module.CheckIn],
    notifier: MemoryNotifier,
) -> None:
    """A hub that is merely late is not a hub that has stopped.

    One interval of silence is an ISP blip, a firmware update on the router, a
    flush that missed its slot. Alerting on it costs more than it is worth: an
    alert people have learned to dismiss is not an alert.
    """
    enrol(tenants.alpha)
    check_in(tenants.alpha, at=T0)
    for offset in (1, 60, INTERVAL_S, INTERVAL_S + 120, 2 * INTERVAL_S - 1):
        result = _sweep(tenants.alpha, now=T0 + timedelta(seconds=offset), notifier=notifier)
        assert result.went_down == (), f"alerted after only {offset}s of silence"
    assert notifier.delivered == []


def test_a_hub_that_stays_down_is_not_re_alerted_on_every_sweep(
    tenants: TwoTenants,
    enrol: Callable[..., str],
    check_in: Callable[..., heartbeat_module.CheckIn],
    notifier: MemoryNotifier,
) -> None:
    """A week of silence is one alert, not two thousand.

    The sweep is meant to run every minute, and a house whose broadband has been
    cut is silent for days. Without the dedupe key that is one notification per
    sweep per day -- which is how a customer ends up muting the one alert that
    tells them the safety system has stopped.
    """
    enrol(tenants.alpha)
    check_in(tenants.alpha, at=T0)
    for minute in range(20, 200, 10):
        result = _sweep(
            tenants.alpha, now=T0 + timedelta(minutes=minute), notifier=notifier
        )
        if minute > 20:
            assert result.went_down == ()
            assert result.still_down == (tenants.alpha.hub_id,)

    assert len(_alerts(tenants.alpha)) == 1
    assert len(notifier.delivered) == 1

    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        state = monitoring_states(session)[0]
    # The count keeps climbing even though the alert does not repeat, because
    # "how long has this been true" is the first question support asks.
    assert state.missed_checkins > MISSED_CHECKINS_BEFORE_ALERT


def test_a_hub_that_comes_back_tells_the_people_who_were_told_it_was_gone(
    tenants: TwoTenants,
    enrol: Callable[..., str],
    check_in: Callable[..., heartbeat_module.CheckIn],
    notifier: MemoryNotifier,
) -> None:
    """The other half of the promise, and the half that is usually forgotten.

    A customer who was told their monitoring had stopped is, until somebody says
    otherwise, a customer who believes their house is unwatched. Resolving the
    alert in a database nobody is looking at does not reach them. The recovery
    message goes to the people who were actually sent the original -- nobody new
    is contacted about an alert they never heard of.
    """
    enrol(tenants.alpha)
    check_in(tenants.alpha, at=T0)
    _sweep(tenants.alpha, now=TWO_MISSES, notifier=notifier)
    assert len(notifier.to_customer()) == 1

    back = check_in(
        tenants.alpha, at=TWO_MISSES + timedelta(minutes=30), notifier=notifier
    )
    assert back.recovered is True
    assert len(back.deliveries) == 1
    assert back.deliveries[0].user_id == tenants.alpha.owner_user_id
    assert "monitoring is back" in back.deliveries[0].summary.lower()

    alerts = _alerts(tenants.alpha)
    assert [alert.status for alert in alerts] == ["resolved"]

    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        state = monitoring_states(session)[0]
    assert state.monitoring_down is False
    assert state.down_since is None

    # And a sweep straight afterwards does not raise it again.
    result = _sweep(
        tenants.alpha, now=TWO_MISSES + timedelta(minutes=31), notifier=notifier
    )
    assert result.went_down == ()
    assert result.still_down == ()


def test_a_hub_that_never_checked_in_at_all_is_measured_from_enrolment(
    tenants: TwoTenants, enrol: Callable[..., str], notifier: MemoryNotifier
) -> None:
    """An install that was commissioned and never phoned home is the worst case.

    It is also the one a naive implementation treats as healthy, because there is
    no "last seen" to compare against and NULL compares false against everything.
    Measuring from enrolment means a van that left before the hub's WiFi was
    working produces an alert the same afternoon.
    """
    enrol(tenants.alpha)
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        assert monitoring_states(session)[0].last_checkin_at is None

    assert _sweep(tenants.alpha, now=ONE_MISS, notifier=notifier).went_down == ()
    assert _sweep(tenants.alpha, now=TWO_MISSES, notifier=notifier).went_down == (
        tenants.alpha.hub_id,
    )
    assert "at all since it was installed" in _alerts(tenants.alpha)[0].summary


def test_a_hub_is_judged_against_its_own_declared_cadence(
    tenants: TwoTenants,
    enrol: Callable[..., str],
    check_in: Callable[..., heartbeat_module.CheckIn],
    notifier: MemoryNotifier,
) -> None:
    """An hourly site is not late at eleven minutes.

    The threshold is two of *this hub's* intervals, not two of a constant chosen
    here. A metered link that checks in hourly and a mains-powered box that
    checks in every five minutes are both keeping their own promise.
    """
    enrol(tenants.alpha)
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        session.execute(
            text("UPDATE hubs SET heartbeat_interval_s = 3600 WHERE id = :h"),
            {"h": tenants.alpha.hub_id},
        )
    check_in(tenants.alpha, at=T0)

    assert _sweep(tenants.alpha, now=TWO_MISSES, notifier=notifier).went_down == ()
    assert _sweep(
        tenants.alpha, now=T0 + timedelta(hours=2, seconds=1), notifier=notifier
    ).went_down == (tenants.alpha.hub_id,)


# ============================================ liveness is reception, not payload


def test_a_backlog_flood_proves_the_hub_is_alive_now(
    tenants: TwoTenants, enrol: Callable[..., str], notifier: MemoryNotifier
) -> None:
    """Yesterday's envelopes arriving today mean the hub is talking to us today.

    This is the interaction between the two halves of this subsystem, and getting
    it backwards is subtle: the hub reconnects after a day offline and floods a
    backlog stamped with yesterday's timestamps. Dating liveness from the payload
    would leave it looking dead until the backlog drained -- and would raise a
    monitoring-down alert about a house that is posting to us at that instant.
    """
    credential = enrol(tenants.alpha)
    with ingest_module.hub_session(credential) as context:
        identity = context.identity

    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        record_checkin(session, hub_id=tenants.alpha.hub_id, at=T0, heartbeats=1)

    down_at = T0 + timedelta(days=1)
    assert _sweep(tenants.alpha, now=down_at, notifier=notifier).went_down == (
        tenants.alpha.hub_id,
    )

    reconnected_at = down_at + timedelta(minutes=5)
    backlog = [
        {
            "id": index,
            "kind": "assurance.heartbeat",
            # Produced yesterday, delivered now.
            "at": (T0 + timedelta(minutes=index)).isoformat(),
            "payload": {"live": True},
            "attempts": 3,
        }
        for index in range(1, 65)
    ]
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        outcome = ingest_module.ingest_batch(
            session, identity, backlog, now=reconnected_at, notifier=notifier
        )
        assert outcome.accepted == 64
        state = monitoring_states(session)[0]

    assert state.last_checkin_at == reconnected_at, (
        "liveness was dated from the payload rather than from reception"
    )
    assert state.monitoring_down is False
    assert [alert.status for alert in _alerts(tenants.alpha)] == ["resolved"]

    # And the sweep a minute later agrees: nothing is wrong here.
    assert _sweep(
        tenants.alpha, now=reconnected_at + timedelta(minutes=1), notifier=notifier
    ).went_down == ()


def test_any_traffic_is_proof_of_life_but_only_a_beat_is_a_beat(
    tenants: TwoTenants,
    enrol: Callable[..., str],
    check_in: Callable[..., heartbeat_module.CheckIn],
) -> None:
    """A report is proof the hub is running; it is not an assurance beat.

    Two different facts, and a support engineer needs both: "the box is
    reachable" and "the module that watches the house is still beating".
    """
    enrol(tenants.alpha)
    check_in(tenants.alpha, at=T0, heartbeats=0)
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        state = monitoring_states(session)[0]
    assert state.last_checkin_at == T0
    assert state.last_heartbeat_at is None

    check_in(tenants.alpha, at=T0 + timedelta(minutes=1), heartbeats=1)
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        state = monitoring_states(session)[0]
    assert state.last_heartbeat_at == T0 + timedelta(minutes=1)


# ==================================================================== tenancy


def test_the_sweep_and_its_rows_stay_inside_one_tenant(
    tenants: TwoTenants,
    enrol: Callable[..., str],
    check_in: Callable[..., heartbeat_module.CheckIn],
    notifier: MemoryNotifier,
    raw_app_sql: Callable[..., List[tuple]],
    platform_engine: Engine,
) -> None:
    """One integrator's fleet page never shows another integrator's houses.

    ``hub_monitoring`` says which of a competitor's customers are having a bad
    week, which is exactly the row an integrator would mind being readable. The
    assertions go through raw SQL as ``veyviz_app`` with no predicate at all, so
    they are about the policy and not about this module's queries.
    """
    for tenant in (tenants.alpha, tenants.beta):
        enrol(tenant)
        check_in(tenant, at=T0)

    # Only alpha is swept, and only alpha's hub goes down.
    assert _sweep(tenants.alpha, now=TWO_MISSES, notifier=notifier).swept == 1
    with db_module.tenant_session(tenants.beta.tenant_id) as session:
        assert monitoring_states(session)[0].monitoring_down is False

    with platform_engine.connect() as connection:
        assert connection.execute(
            text("SELECT count(*) FROM hub_monitoring")
        ).scalar_one() == 2

    rows_a = raw_app_sql("SELECT * FROM hub_monitoring", tenant=tenants.alpha.tenant_id)
    rows_b = raw_app_sql("SELECT * FROM hub_monitoring", tenant=tenants.beta.tenant_id)
    assert len(rows_a) == 1 and len(rows_b) == 1
    assert rows_a != rows_b
    assert raw_app_sql("SELECT * FROM hub_monitoring") == []
    assert (
        raw_app_sql(
            "SELECT * FROM hub_monitoring WHERE hub_id = %s",
            (tenants.beta.hub_id,),
            tenant=tenants.alpha.tenant_id,
        )
        == []
    )


def test_a_check_in_cannot_be_recorded_against_another_tenants_hub(
    tenants: TwoTenants, enrol: Callable[..., str]
) -> None:
    """A real hub id from another integrator is refused like an invented one."""
    enrol(tenants.beta)
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        with pytest.raises(alerts_module.UnknownHub):
            record_checkin(session, hub_id=tenants.beta.hub_id, at=T0)
        with pytest.raises(alerts_module.UnknownHub):
            record_checkin(session, hub_id=uuid.uuid4(), at=T0)


def test_the_fleet_sweep_covers_every_integrator_separately(
    tenants: TwoTenants, enrol: Callable[..., str], notifier: MemoryNotifier
) -> None:
    """The scheduled job: one transaction per tenant, every tenant covered.

    Enumerating tenants is the one question that cannot be asked from inside a
    tenant context, so it is asked once through the platform connection and every
    piece of real work then happens inside an ordinary per-tenant session where
    the policies apply as usual.
    """
    for tenant in (tenants.alpha, tenants.beta):
        enrol(tenant)

    results = sweep_every_tenant(now=TWO_MISSES, notifier=notifier)
    assert set(results) == {tenants.alpha.tenant_id, tenants.beta.tenant_id}
    assert results[tenants.alpha.tenant_id].went_down == (tenants.alpha.hub_id,)
    assert results[tenants.beta.tenant_id].went_down == (tenants.beta.hub_id,)

    # Two customers, two notifications, each about their own house.
    told = notifier.to_customer()
    assert {delivery.hub_id for delivery in told} == {
        tenants.alpha.hub_id,
        tenants.beta.hub_id,
    }
    assert {delivery.user_id for delivery in told} == {
        tenants.alpha.owner_user_id,
        tenants.beta.owner_user_id,
    }


# ==================================================================== the API


def test_the_heartbeat_endpoint_records_a_check_in(
    tenants: TwoTenants, enrol: Callable[..., str], api: TestClient
) -> None:
    """A small request that works when a batch upload would not.

    A hub whose queue is enormous, or whose last batch was refused, must still be
    able to say "I am here" -- otherwise a backlog problem becomes a
    monitoring-down alert about a house that is perfectly fine.
    """
    credential = enrol(tenants.alpha)
    response = api.post(
        "/v1/heartbeat",
        json={
            "agent_version": "1.4.2",
            "queue_depth": 812,
            "monitoring_live": True,
            "at": T0.isoformat(),
        },
        headers={"Authorization": f"Bearer {credential}"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["heartbeat_interval_s"] == INTERVAL_S
    received = datetime.fromisoformat(body["received_at"])
    down_after = datetime.fromisoformat(body["monitoring_down_after"])
    assert down_after - received == timedelta(
        seconds=INTERVAL_S * MISSED_CHECKINS_BEFORE_ALERT
    )
    # Inert: counts and times, and nothing a hub could act on even if it read it.
    assert set(body) == {
        "received_at",
        "heartbeat_interval_s",
        "monitoring_down_after",
        "recovered",
    }

    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        state = monitoring_states(session)[0]
        version = session.execute(
            text("SELECT agent_version FROM hubs WHERE id = :h"),
            {"h": tenants.alpha.hub_id},
        ).scalar_one()
    assert state.last_heartbeat_at is not None
    assert version == "1.4.2"
    # What the hub said about itself is kept beside what we observed, and never
    # mixed into it: the queue depth is the next question support asks once the
    # hub is known to be reachable.
    assert state.last_queue_depth == 812
    assert state.hub_reported_live is True


def test_the_heartbeat_endpoint_needs_a_hub_credential(api: TestClient) -> None:
    """An unauthenticated check-in would let anyone silence a real alert."""
    assert api.post("/v1/heartbeat", json={}).status_code == 401
    assert (
        api.post(
            "/v1/heartbeat",
            json={},
            headers={"Authorization": f"Bearer veyviz-hub.{uuid.uuid4()}.invented"},
        ).status_code
        == 401
    )


def test_a_hub_with_a_wrong_clock_still_checks_in(
    tenants: TwoTenants, enrol: Callable[..., str], api: TestClient
) -> None:
    """A hub five hours out is alive, and its check-in counts.

    Refusing it would turn a clock problem into a monitoring-down alert about a
    house that is talking to us. The skew is logged instead, because every event
    that hub sends is dated by that clock and somebody will eventually ask why
    the history looks wrong.
    """
    credential = enrol(tenants.alpha)
    response = api.post(
        "/v1/heartbeat",
        json={"at": (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()},
        headers={"Authorization": f"Bearer {credential}"},
    )
    assert response.status_code == 200
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        state = monitoring_states(session)[0]
    assert state.last_checkin_at is not None
    # Recorded from our clock, not from the hub's.
    assert (datetime.now(timezone.utc) - state.last_checkin_at) < timedelta(minutes=1)


def test_the_customer_can_see_whether_they_are_being_watched(
    tenants: TwoTenants,
    enrol: Callable[..., str],
    check_in: Callable[..., heartbeat_module.CheckIn],
    notifier: MemoryNotifier,
    principal_holder: Dict[str, Optional[auth.Principal]],
    as_person: Callable[..., auth.Principal],
    api: TestClient,
) -> None:
    """The screen somebody opens to ask "is this thing actually working?"

    It answers from the cloud's own reception record rather than from anything
    the hub claims about itself, because the case that matters is the one where
    the hub cannot claim anything.
    """
    enrol(tenants.alpha)
    check_in(tenants.alpha, at=T0)
    _sweep(tenants.alpha, now=TWO_MISSES, notifier=notifier)

    principal_holder["principal"] = as_person(
        tenants.alpha, tenants.alpha.owner_user_id
    )
    response = api.get("/v1/monitoring")
    assert response.status_code == 200
    body = response.json()
    assert len(body) == 1
    assert body[0]["hub_id"] == str(tenants.alpha.hub_id)
    assert body[0]["monitoring_down"] is True
    assert body[0]["missed_checkins"] >= MISSED_CHECKINS_BEFORE_ALERT

    # The other integrator's customer sees their own house and only their own.
    principal_holder["principal"] = as_person(tenants.beta, tenants.beta.owner_user_id)
    beta_body = api.get("/v1/monitoring").json()
    assert [item["hub_id"] for item in beta_body] == [str(tenants.beta.hub_id)]
    assert beta_body[0]["monitoring_down"] is False

    principal_holder["principal"] = None
    assert api.get("/v1/monitoring").status_code == 401
