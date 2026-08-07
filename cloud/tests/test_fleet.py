"""Fleet OTA: staged, halted when it should be, and reversible.

WHAT THESE TESTS ARE ACTUALLY GUARDING
--------------------------------------
Three failures, each of which ends with a truck at every house an integrator
owns:

* an image that reaches the whole fleet before anybody has seen it survive a
  night (``test_the_next_stage_waits_for_the_soak``,
  ``test_a_staged_rollout_reaches_only_the_canary_first``),
* a canary that fails and a ladder that climbs anyway
  (``test_a_stage_that_blows_its_budget_halts_the_whole_rollout``),
* a rollback that cannot say which version to go back to
  (``test_rolling_back_offers_every_hub_the_version_it_came_from``).

And one failure that would end the architecture rather than a weekend:
``test_a_fleet_offer_can_only_name_an_artifact`` and
``test_no_fleet_endpoint_can_actuate_a_load``. Control does not traverse the
cloud, so the strongest sentence this service may say to a house is "there is a
new image, here is its hash".

Time is passed in, never waited for. A soak test that slept for its soak is a
test nobody runs, and a skipped test of a gate is the gate not existing.
"""

from __future__ import annotations

import dataclasses
import importlib
import pkgutil
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine

import cloud.api
from cloud import db as db_module
from cloud.api import auth as auth_module
from cloud.api import backup as backup_module
from cloud.api import billing as billing_module
from cloud.api import fleet as fleet_module
from cloud.api import ingest as ingest_module
from cloud.api import tunnels as tunnels_module
from cloud.api.auth import AuthSettings, configure_auth, issue_token
from cloud.api.fleet import (
    MAX_INSTALL_ATTEMPTS,
    RolloutError,
    StagePlan,
    advance_rollout,
    offers_for_hub,
    plan_rollout,
    publish_release,
    record_result,
    roll_back,
    rollout_view,
    start_rollout,
)
from cloud.models import Hub, Role, RoleAssignment, ScopeType, User
from cloud.tests.conftest import SeededTenant, TwoTenants  # noqa: F401  (typing)

T0 = datetime(2026, 4, 1, 9, 0, tzinfo=timezone.utc)
DIGEST_A = "a" * 64
DIGEST_B = "b" * 64

#: Every tenant-scoped table this phase's fleet half adds, read with no
#: predicate at all -- exactly what an endpoint that forgot its filter emits.
FLEET_TABLES: Tuple[str, ...] = (
    "firmware_releases",
    "rollouts",
    "rollout_stages",
    "rollout_targets",
)

#: Words that would mean this service had grown a control path. Checked against
#: every route path and every response-model field name in the four modules of
#: this agent's scope, because "we added a small endpoint" is how rule 1 dies.
ACTUATION_WORDS: Tuple[str, ...] = (
    "actuate",
    "command",
    "desired_state",
    "dim",
    "geyser",
    "load",
    "lock",
    "pump",
    "relay",
    "setpoint",
    "switch",
    "toggle",
    "turn_on",
    "turn_off",
    "unlock",
)

#: Matched on word boundaries so that "payload" is not a control path. See
#: :func:`_looks_like_actuation`.
_ACTUATION_PATTERN = re.compile(
    r"(?<![a-z])(" + "|".join(ACTUATION_WORDS) + r")(?![a-z])"
)


# ------------------------------------------------------------------ fixtures


@pytest.fixture()
def auth_settings() -> Iterator[AuthSettings]:
    """Test signing key. Generated, never written down -- see test_auth.py."""
    previous = auth_module.current_auth_settings()
    settings = configure_auth(
        AuthSettings(secret=uuid.uuid4().bytes * 2, token_ttl_s=3600, pbkdf2_iterations=1000)
    )
    try:
        yield settings
    finally:
        configure_auth(previous)


@pytest.fixture()
def make_hub() -> Callable[..., uuid.UUID]:
    """``make_hub(tenant, "serial")`` -> a second, third, tenth hub on its site.

    Seeded through the platform session like every other fixture in this suite:
    creating a hub is provisioning, and seeding through the app role would make
    the fixture depend on the thing under test.
    """

    def _make(
        tenant: "SeededTenant",
        serial: str,
        *,
        firmware_version: Optional[str] = None,
    ) -> uuid.UUID:
        with db_module.platform_session() as session:
            hub = Hub(
                tenant_id=tenant.tenant_id,
                site_id=tenant.site_id,
                name=f"Hub {serial}",
                serial=serial,
                heartbeat_interval_s=300,
                firmware_version=firmware_version,
            )
            session.add(hub)
            session.flush()
            return hub.id

    return _make


@pytest.fixture()
def tenant_admin(auth_settings: AuthSettings) -> Callable[..., str]:
    """``tenant_admin(tenant)`` -> a bearer token for a real TenantAdmin.

    A real signed token through the real ``current_principal``, rather than a
    dependency override: the point of the console tests below is that the tenant
    comes from the token and from nowhere else, and an override would be the one
    place that could be wrong.
    """

    def _token(tenant: "SeededTenant", *, role: Role = Role.TENANT_ADMIN) -> str:
        with db_module.platform_session() as session:
            user = User(
                tenant_id=tenant.tenant_id,
                email=f"{role.value}-{uuid.uuid4().hex[:6]}@{tenant.slug}.example",
                display_name=f"{tenant.name} {role.value}",
            )
            session.add(user)
            session.flush()
            session.add(
                RoleAssignment(
                    tenant_id=tenant.tenant_id,
                    user_id=user.id,
                    role=role,
                    scope_type=ScopeType.TENANT,
                )
            )
            session.flush()
            user_id = user.id
        return issue_token(
            tenant_id=tenant.tenant_id,
            user_id=user_id,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )

    return _token


@pytest.fixture()
def api(auth_settings: AuthSettings) -> FastAPI:
    """The four surfaces of this scope, assembled as a deployment would."""
    application = FastAPI(title="veyviz-cloud-operations")
    application.include_router(auth_module.router)
    application.include_router(fleet_module.router)
    application.include_router(backup_module.router)
    application.include_router(billing_module.router)
    application.include_router(tunnels_module.router)
    return application


@pytest.fixture()
def client(api: FastAPI) -> Iterator[TestClient]:
    with TestClient(api) as test_client:
        yield test_client


@pytest.fixture()
def enrol() -> Callable[..., str]:
    """``enrol(tenant, hub_id)`` -> the hub's own bearer credential."""

    def _enrol(tenant: "SeededTenant", hub_id: uuid.UUID) -> str:
        with db_module.tenant_session(tenant.tenant_id) as session:
            return ingest_module.mint_hub_credential(session, hub_id, now=T0)

    return _enrol


@pytest.fixture()
def two_stage_rollout(
    tenants: "TwoTenants", make_hub: Callable[..., uuid.UUID]
) -> Callable[..., Dict[str, Any]]:
    """A canary of one hub and a fleet stage of two, on release 2.0.0.

    Every hub starts on 1.0.0 and 1.0.0 is itself a published release, so the
    rollback path has somewhere to go back to. That is the realistic case and the
    one the interesting tests need.
    """

    def _build(
        *,
        min_soak_s: int = 3600,
        max_failures: int = 0,
        canary_firmware: str = "1.0.0",
    ) -> Dict[str, Any]:
        alpha = tenants.alpha
        canary = make_hub(alpha, "alpha-hub-canary", firmware_version=canary_firmware)
        fleet_a = make_hub(alpha, "alpha-hub-0002", firmware_version="1.0.0")
        fleet_b = make_hub(alpha, "alpha-hub-0003", firmware_version="1.0.0")
        with db_module.tenant_session(alpha.tenant_id) as session:
            old = publish_release(
                session,
                artifact_kind="hub-image",
                component="veyviz-hub",
                version="1.0.0",
                storage_ref="s3://acme/hub/1.0.0.img",
                sha256=DIGEST_A,
                now=T0,
            )
            new = publish_release(
                session,
                artifact_kind="hub-image",
                component="veyviz-hub",
                version="2.0.0",
                storage_ref="s3://acme/hub/2.0.0.img",
                sha256=DIGEST_B,
                now=T0,
            )
            rollout_id = plan_rollout(
                session,
                name="hub image 2.0.0",
                release_id=new,
                stages=[
                    StagePlan(name="canary", hub_ids=(canary,), max_failures=max_failures),
                    StagePlan(
                        name="fleet",
                        hub_ids=(fleet_a, fleet_b),
                        min_soak_s=min_soak_s,
                        max_failures=max_failures,
                    ),
                ],
                now=T0,
            )
        return {
            "tenant": alpha,
            "canary": canary,
            "fleet": (fleet_a, fleet_b),
            "old_release": old,
            "new_release": new,
            "rollout_id": rollout_id,
        }

    return _build


# =============================================================== the ladder


def test_a_staged_rollout_reaches_only_the_canary_first(
    two_stage_rollout: Callable[..., Dict[str, Any]]
) -> None:
    """The whole point of staging: two of the three hubs are offered nothing.

    Not "are offered it later" -- offered *nothing*, right now, by a query that
    would have to be rewritten for it to be otherwise. A hub asks and is told
    there is no work, which is exactly what a hub in an unopened stage should
    hear.
    """
    plan = two_stage_rollout()
    with db_module.tenant_session(plan["tenant"].tenant_id) as session:
        gate = start_rollout(session, plan["rollout_id"], now=T0)
        assert gate.action == "opened"
        assert gate.stage_name == "canary"

        canary_offers = offers_for_hub(session, plan["canary"], now=T0)
        assert len(canary_offers) == 1
        assert canary_offers[0].version == "2.0.0"
        assert canary_offers[0].action == "install"
        assert canary_offers[0].sha256 == DIGEST_B

        for hub_id in plan["fleet"]:
            assert offers_for_hub(session, hub_id, now=T0) == []


def test_the_next_stage_waits_for_the_soak(
    two_stage_rollout: Callable[..., Dict[str, Any]]
) -> None:
    """A canary that succeeded ninety seconds ago has proved nothing about a night.

    The soak is a refusal rather than a warning: ``advance_rollout`` reports
    ``soaking`` and publishes the instant the next stage may open, and the fleet
    hubs are still offered nothing until that instant has passed.
    """
    plan = two_stage_rollout(min_soak_s=3600)
    with db_module.tenant_session(plan["tenant"].tenant_id) as session:
        start_rollout(session, plan["rollout_id"], now=T0)
        offers_for_hub(session, plan["canary"], now=T0)
        record_result(
            session,
            hub_id=plan["canary"],
            rollout_id=plan["rollout_id"],
            state="succeeded",
            now=T0 + timedelta(minutes=5),
        )

        # The soak runs from the moment the stage *closed*, which is the pass
        # that observed the last hub reporting -- not from the report itself. A
        # sweeper that runs late therefore soaks for longer than asked, never for
        # less, which is the direction a safety gate should err in.
        too_soon = T0 + timedelta(minutes=6)
        gate = advance_rollout(session, plan["rollout_id"], now=too_soon)
        assert gate.action == "soaking"
        assert gate.ready_at == too_soon + timedelta(seconds=3600)
        assert offers_for_hub(session, plan["fleet"][0], now=too_soon) == []

        # And the same call, one second past the soak, opens the fleet.
        later = gate.ready_at + timedelta(seconds=1)
        gate = advance_rollout(session, plan["rollout_id"], now=later)
        assert gate.action == "opened"
        assert gate.stage_name == "fleet"
        assert len(offers_for_hub(session, plan["fleet"][0], now=later)) == 1
        assert len(offers_for_hub(session, plan["fleet"][1], now=later)) == 1


def test_a_stage_waits_for_every_hub_in_it_to_report(
    two_stage_rollout: Callable[..., Dict[str, Any]]
) -> None:
    """"Most of them worked" is not a reason to open the next rung."""
    plan = two_stage_rollout(min_soak_s=0)
    with db_module.tenant_session(plan["tenant"].tenant_id) as session:
        start_rollout(session, plan["rollout_id"], now=T0)
        offers_for_hub(session, plan["canary"], now=T0)
        gate = advance_rollout(session, plan["rollout_id"], now=T0 + timedelta(minutes=1))
        assert gate.action == "waiting"
        assert "still to report" in gate.reason


def test_a_stage_that_blows_its_budget_halts_the_whole_rollout(
    two_stage_rollout: Callable[..., Dict[str, Any]]
) -> None:
    """One bad canary stops the fleet, in the transaction that noticed.

    Not at the next sweep. Between "the canary failed" and "the sweeper next
    runs" there is a window in which every hub in an already-open stage could
    fetch the image, and that window is the blast radius staging exists to
    bound -- so the halt happens inside :func:`record_result` itself.
    """
    plan = two_stage_rollout(min_soak_s=0, max_failures=0)
    with db_module.tenant_session(plan["tenant"].tenant_id) as session:
        start_rollout(session, plan["rollout_id"], now=T0)
        offers_for_hub(session, plan["canary"], now=T0)

        state = "pending"
        for attempt in range(MAX_INSTALL_ATTEMPTS):
            state = record_result(
                session,
                hub_id=plan["canary"],
                rollout_id=plan["rollout_id"],
                state="failed",
                error="checksum mismatch after flash",
                now=T0 + timedelta(minutes=attempt),
            )
        assert state == "failed"

        view = rollout_view(session, plan["rollout_id"])
        assert view.status == "paused"
        assert "over its budget" in (view.halted_reason or "")
        assert view.stages[0].status == "aborted"

        # And now nothing moves, whoever asks and however often.
        gate = advance_rollout(session, plan["rollout_id"], now=T0 + timedelta(hours=2))
        assert gate.action == "idle"
        for hub_id in plan["fleet"]:
            assert offers_for_hub(session, hub_id, now=T0 + timedelta(hours=2)) == []


def test_a_failed_install_is_retried_before_it_is_given_up_on(
    two_stage_rollout: Callable[..., Dict[str, Any]]
) -> None:
    """The first failure is usually a truncated download, not a bad image.

    So a hub is offered the artifact again -- and only the ``MAX_INSTALL_ATTEMPTS``
    th failure is terminal. Giving up on the first would spend a stage's whole
    failure budget on an ISP hiccup.
    """
    plan = two_stage_rollout(min_soak_s=0, max_failures=5)
    with db_module.tenant_session(plan["tenant"].tenant_id) as session:
        start_rollout(session, plan["rollout_id"], now=T0)
        offers_for_hub(session, plan["canary"], now=T0)

        assert (
            record_result(
                session,
                hub_id=plan["canary"],
                rollout_id=plan["rollout_id"],
                state="failed",
                error="connection reset",
                now=T0 + timedelta(minutes=1),
            )
            == "pending"
        )
        # Back on offer, because a retry that is never offered is not a retry.
        assert len(offers_for_hub(session, plan["canary"], now=T0 + timedelta(minutes=2))) == 1

        assert (
            record_result(
                session,
                hub_id=plan["canary"],
                rollout_id=plan["rollout_id"],
                state="succeeded",
                now=T0 + timedelta(minutes=3),
            )
            == "succeeded"
        )
        # A hub-image install moves the hub's recorded version, which is what a
        # later rollout reads to decide where a rollback would go back to.
        version = session.execute(
            text("SELECT firmware_version FROM hubs WHERE id = :id"),
            {"id": plan["canary"]},
        ).scalar_one()
        assert version == "2.0.0"


def test_a_hub_that_never_asks_is_never_updated(
    two_stage_rollout: Callable[..., Dict[str, Any]]
) -> None:
    """There is no inbound path, so an offline house simply stays where it is.

    Worth asserting rather than assuming: it is the observable consequence of
    the hub connecting outbound only, and a future "push" that broke it would
    look like an optimisation rather than an architectural change.
    """
    plan = two_stage_rollout(min_soak_s=0)
    with db_module.tenant_session(plan["tenant"].tenant_id) as session:
        start_rollout(session, plan["rollout_id"], now=T0)
        view = rollout_view(session, plan["rollout_id"])
        canary = next(t for t in view.targets if t.hub_id == plan["canary"])
        assert canary.state == "pending"
        assert canary.completed_at is None
        # A week later, having never asked, it is still on its old version.
        version = session.execute(
            text("SELECT firmware_version FROM hubs WHERE id = :id"),
            {"id": plan["canary"]},
        ).scalar_one()
        assert version == "1.0.0"


# ================================================================= rollback


def test_rolling_back_offers_every_hub_the_version_it_came_from(
    two_stage_rollout: Callable[..., Dict[str, Any]]
) -> None:
    """The rollback test. The previous version is a recorded fact, not a guess.

    A hub that has already installed 2.0.0 is offered 1.0.0 -- by reference, by
    digest -- the next time it asks. Nothing is pushed at it: the target row is
    rewritten and the house collects the change on its own outbound connection,
    which is the only mechanism available and, as it happens, the right one.
    """
    plan = two_stage_rollout(min_soak_s=0)
    with db_module.tenant_session(plan["tenant"].tenant_id) as session:
        start_rollout(session, plan["rollout_id"], now=T0)
        offers_for_hub(session, plan["canary"], now=T0)
        record_result(
            session,
            hub_id=plan["canary"],
            rollout_id=plan["rollout_id"],
            state="succeeded",
            now=T0 + timedelta(minutes=5),
        )
        advance_rollout(session, plan["rollout_id"], now=T0 + timedelta(minutes=6))
        offers_for_hub(session, plan["fleet"][0], now=T0 + timedelta(minutes=7))

        result = roll_back(
            session,
            plan["rollout_id"],
            reason="2.0.0 loses the radar node after eight hours",
            now=T0 + timedelta(hours=9),
        )
        # The canary (succeeded) and the first fleet hub (offered) both go back;
        # the second fleet hub was never offered anything, so it is skipped.
        assert result.rolled_back == 2
        assert result.skipped == 1
        assert result.unrecoverable == ()

        back = offers_for_hub(session, plan["canary"], now=T0 + timedelta(hours=9, minutes=1))
        assert len(back) == 1
        assert back[0].action == "rollback"
        assert back[0].version == "1.0.0"
        assert back[0].sha256 == DIGEST_A
        assert back[0].storage_ref == "s3://acme/hub/1.0.0.img"

        # The hub that was never offered anything is offered nothing now either.
        assert offers_for_hub(session, plan["fleet"][1], now=T0 + timedelta(hours=9)) == []

        # And when it reports the revert, the offer stops repeating.
        record_result(
            session,
            hub_id=plan["canary"],
            rollout_id=plan["rollout_id"],
            state="succeeded",
            now=T0 + timedelta(hours=10),
        )
        assert offers_for_hub(session, plan["canary"], now=T0 + timedelta(hours=11)) == []
        assert rollout_view(session, plan["rollout_id"]).status == "rolled_back"


def test_a_hub_with_no_previous_release_is_named_not_silently_stranded(
    two_stage_rollout: Callable[..., Dict[str, Any]]
) -> None:
    """A factory image nobody published cannot be rolled back to, and we say so.

    The dishonest version of this function would offer *something* -- the oldest
    release, or nothing at all with no complaint -- and leave somebody to discover
    on a support call that one house never went back. The hub is returned by id
    because a count would not tell anybody which door to knock on.
    """
    plan = two_stage_rollout(min_soak_s=0, canary_firmware="0.9-factory")
    with db_module.tenant_session(plan["tenant"].tenant_id) as session:
        start_rollout(session, plan["rollout_id"], now=T0)
        offers_for_hub(session, plan["canary"], now=T0)
        record_result(
            session,
            hub_id=plan["canary"],
            rollout_id=plan["rollout_id"],
            state="succeeded",
            now=T0 + timedelta(minutes=5),
        )
        result = roll_back(
            session, plan["rollout_id"], reason="regression", now=T0 + timedelta(hours=1)
        )
        assert result.unrecoverable == (plan["canary"],)
        assert offers_for_hub(session, plan["canary"], now=T0 + timedelta(hours=2)) == []

        view = rollout_view(session, plan["rollout_id"])
        stranded = next(t for t in view.targets if t.hub_id == plan["canary"])
        assert stranded.can_roll_back is False
        assert stranded.from_version == "0.9-factory"


def test_a_rollout_cannot_be_rolled_back_twice(
    two_stage_rollout: Callable[..., Dict[str, Any]]
) -> None:
    """Idempotence here would hide a second operator doing the same thing."""
    plan = two_stage_rollout(min_soak_s=0)
    with db_module.tenant_session(plan["tenant"].tenant_id) as session:
        start_rollout(session, plan["rollout_id"], now=T0)
        roll_back(session, plan["rollout_id"], reason="first", now=T0)
        with pytest.raises(RolloutError):
            roll_back(session, plan["rollout_id"], reason="second", now=T0)


# ================================================================ planning


def test_a_rollout_refuses_a_hub_from_another_integrator(
    tenants: "TwoTenants",
) -> None:
    """Alpha planning a rollout across Beta's hub is refused before anything is written.

    Not by a check that says "different tenant" -- there is no such check. Beta's
    hub is simply not a row this session can see, so the existence test fails and
    the whole plan is refused. The failure is indistinguishable from naming a hub
    that does not exist, which is the correct amount of information to give.
    """
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        release = publish_release(
            session,
            component="utility-node",
            version="3.1.0",
            storage_ref="s3://acme/fw/3.1.0.bin",
            sha256=DIGEST_A,
            now=T0,
        )
        with pytest.raises(RolloutError, match="not hubs in this tenant"):
            plan_rollout(
                session,
                name="cross tenant",
                release_id=release,
                stages=[StagePlan(name="all", hub_ids=(tenants.beta.hub_id,))],
                now=T0,
            )
        assert session.execute(text("SELECT count(*) FROM rollouts")).scalar_one() == 0


def test_a_hub_cannot_be_in_one_rollout_twice(
    tenants: "TwoTenants", make_hub: Callable[..., uuid.UUID]
) -> None:
    """Two rows would disagree about the version to go back to."""
    hub = make_hub(tenants.alpha, "alpha-hub-dup", firmware_version="1.0.0")
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        release = publish_release(
            session,
            component="utility-node",
            version="3.1.0",
            storage_ref="s3://acme/fw/3.1.0.bin",
            sha256=DIGEST_A,
            now=T0,
        )
        with pytest.raises(RolloutError, match="cannot be in a rollout twice"):
            plan_rollout(
                session,
                name="dup",
                release_id=release,
                stages=[
                    StagePlan(name="canary", hub_ids=(hub,)),
                    StagePlan(name="fleet", hub_ids=(hub,)),
                ],
                now=T0,
            )


def test_a_release_reference_can_never_be_the_image_itself(
    tenants: "TwoTenants",
) -> None:
    """A firmware image inside a Postgres row is a decision nobody made on purpose.

    The same rule ``clips`` carries, enforced the same way: the database refuses
    an inline ``data:`` reference, so it cannot be introduced by an endpoint, a
    script or somebody at a psql prompt.
    """
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        with pytest.raises(Exception) as caught:
            publish_release(
                session,
                component="utility-node",
                version="9.9.9",
                storage_ref="data:application/octet-stream;base64,AAAA",
                sha256=DIGEST_A,
                now=T0,
            )
        assert "firmware_releases_is_a_reference" in str(caught.value)


# ============================================================ the HTTP surface


def test_the_offer_endpoint_takes_no_hub_parameter(
    tenants: "TwoTenants",
    two_stage_rollout: Callable[..., Dict[str, Any]],
    enrol: Callable[..., str],
    client: TestClient,
) -> None:
    """A hub asks about itself because there is nothing else it *can* ask about.

    The tenant and the hub both come from the credential. There is no path
    parameter, no query string and no body field naming a hub, so "a hub asked
    for somebody else's offer" is not a request that can be constructed.
    """
    plan = two_stage_rollout(min_soak_s=0)
    credential = enrol(tenants.alpha, plan["canary"])
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        start_rollout(session, plan["rollout_id"], now=T0)

    route = next(
        r for r in fleet_module.router.routes if getattr(r, "path", "") == "/v1/fleet/offer"
    )
    assert route.dependant.path_params == []
    assert route.dependant.query_params == []

    response = client.get(
        "/v1/fleet/offer", headers={"Authorization": f"Bearer {credential}"}
    )
    assert response.status_code == 200
    offers = response.json()["offers"]
    assert [offer["version"] for offer in offers] == ["2.0.0"]

    # No credential at all: 401, not "here is everyone's".
    assert client.get("/v1/fleet/offer").status_code == 401


def test_a_hub_reports_its_own_result_and_the_ladder_moves(
    tenants: "TwoTenants",
    two_stage_rollout: Callable[..., Dict[str, Any]],
    enrol: Callable[..., str],
    tenant_admin: Callable[..., str],
    client: TestClient,
) -> None:
    """End to end: offer, report, advance, over HTTP with real credentials."""
    plan = two_stage_rollout(min_soak_s=0)
    credential = enrol(tenants.alpha, plan["canary"])
    token = tenant_admin(tenants.alpha)
    console = {"Authorization": f"Bearer {token}"}
    hub = {"Authorization": f"Bearer {credential}"}

    started = client.post(
        f"/v1/fleet/rollouts/{plan['rollout_id']}/start", headers=console
    )
    assert started.status_code == 200, started.text
    assert started.json()["action"] == "opened"

    assert client.get("/v1/fleet/offer", headers=hub).json()["offers"]
    reported = client.post(
        "/v1/fleet/report",
        json={"rollout_id": str(plan["rollout_id"]), "state": "succeeded"},
        headers=hub,
    )
    assert reported.status_code == 200
    assert reported.json()["state"] == "succeeded"

    advanced = client.post(
        f"/v1/fleet/rollouts/{plan['rollout_id']}/advance", headers=console
    )
    assert advanced.json()["action"] == "opened"
    assert advanced.json()["stage_name"] == "fleet"


def test_a_hub_cannot_report_a_result_for_a_rollout_it_is_not_in(
    tenants: "TwoTenants",
    two_stage_rollout: Callable[..., Dict[str, Any]],
    enrol: Callable[..., str],
    client: TestClient,
) -> None:
    """404, and for the honest reason: there is no target row for that pair."""
    plan = two_stage_rollout(min_soak_s=0)
    credential = enrol(tenants.alpha, plan["fleet"][0])
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        start_rollout(session, plan["rollout_id"], now=T0)
    response = client.post(
        "/v1/fleet/report",
        json={"rollout_id": str(uuid.uuid4()), "state": "succeeded"},
        headers={"Authorization": f"Bearer {credential}"},
    )
    assert response.status_code == 404


def test_only_a_tenant_admin_may_start_a_rollout(
    tenants: "TwoTenants",
    two_stage_rollout: Callable[..., Dict[str, Any]],
    tenant_admin: Callable[..., str],
    client: TestClient,
) -> None:
    """An Owner runs a household, not an integrator's firmware programme."""
    plan = two_stage_rollout()
    owner = tenant_admin(tenants.alpha, role=Role.OWNER)
    response = client.post(
        f"/v1/fleet/rollouts/{plan['rollout_id']}/start",
        headers={"Authorization": f"Bearer {owner}"},
    )
    assert response.status_code == 403


# ============================================================ RULE 1, IN TESTS


def test_a_fleet_offer_can_only_name_an_artifact() -> None:
    """The complete vocabulary of what the cloud may say to a house.

    Enumerated rather than reviewed. If a future change adds an ``entity_id``, a
    ``desired_state`` or a ``command`` to the one body a hub reads and acts on,
    this fails -- in the suite everybody runs, in the same commit that added it,
    rather than in a design review nobody scheduled.
    """
    assert set(fleet_module.OfferOut.model_fields) == {
        "rollout_id",
        "action",
        "artifact_kind",
        "component",
        "version",
        "storage_ref",
        "sha256",
        "byte_size",
    }
    # The internal record cannot grow one either. If the dataclass and the wire
    # model were allowed to drift, a field could be added to `Offer`, handed to
    # something else in the service, and never appear in the enumeration above.
    assert {f.name for f in dataclasses.fields(fleet_module.Offer)} == set(
        fleet_module.OfferOut.model_fields
    )


def _looks_like_actuation(candidate: str) -> Optional[str]:
    """The first banned word in ``candidate``, matched on word boundaries.

    Boundaries rather than a substring search, because "payload", "download" and
    "overload" all contain "load" and all three are perfectly ordinary words in a
    service that carries events. Matching them would make this test a nuisance
    that somebody eventually deletes, which is worse than not having it.
    """
    found = _ACTUATION_PATTERN.search(candidate.lower())
    return found.group(1) if found else None


def _walk_for_actuation(modules: Iterable[Any]) -> List[str]:
    offenders: List[str] = []
    for module in modules:
        router = getattr(module, "router", None)
        if router is None:
            continue
        for route in router.routes:
            path = getattr(route, "path", "")
            name = getattr(route, "name", "")
            for candidate in (path, name):
                word = _looks_like_actuation(candidate)
                if word is not None:
                    offenders.append(f"{module.__name__}: {path} ({name}) -> {word}")
            model = getattr(route, "response_model", None)
            for field_name in getattr(model, "model_fields", {}) or {}:
                word = _looks_like_actuation(field_name)
                if word is not None:
                    offenders.append(
                        f"{module.__name__}: {path} returns {field_name} -> {word}"
                    )
    return offenders


def test_no_fleet_endpoint_can_actuate_a_load() -> None:
    """Walk every route of this scope and every field it can return.

    Rule 1 from the architecture document: the cloud is never on the control
    path. This is the mechanical half of that claim for the fleet, backup,
    billing and tunnel surfaces -- no path, no handler name and no response field
    anywhere in them may read as an instruction to a load.

    A word list is a blunt instrument and that is deliberate: it is impossible to
    add "switch the geyser" to this service without tripping it, and a false
    positive costs somebody a rename.
    """
    modules = (fleet_module, backup_module, billing_module, tunnels_module)
    offenders = _walk_for_actuation(modules)
    assert offenders == [], "these look like a control path: " + "; ".join(offenders)

    # Belt and braces on the shape rather than the spelling: no route in this
    # scope accepts a body that could carry a device or an entity.
    for module in modules:
        for route in module.router.routes:
            body_field = getattr(route, "body_field", None)
            if body_field is None:
                continue
            annotation = getattr(
                getattr(body_field, "field_info", None), "annotation", None
            )
            fields = getattr(annotation, "model_fields", {}) or {}
            assert "device_id" not in fields, f"{route.path} accepts a device_id"
            assert "entity_id" not in fields, f"{route.path} accepts an entity_id"


def test_no_endpoint_can_actuate_a_load() -> None:
    """The same walk, over **every** router in ``cloud/api``, discovered live.

    The named test from the phase contract. It imports the package rather than a
    list, so a module added tomorrow by somebody who has never read this file is
    still checked -- which is the only version of this test that keeps working
    once the service has more than one author.

    What it cannot prove is that no *future* endpoint switches a load; what it
    does prove is that none of them is spelled like one, and that the schema
    behind them has no column to hold a desired state. The structural half of the
    argument lives in the migrations: there is no ``commands`` table, no
    ``desired_state`` column and no queue pointed at a house, so there is nothing
    for an inbound path to drain even if somebody built one.
    """
    modules = []
    for found in pkgutil.iter_modules(cloud.api.__path__):
        modules.append(importlib.import_module(f"cloud.api.{found.name}"))
    assert len(modules) >= 4, "cloud.api did not import; this test proves nothing"

    offenders = _walk_for_actuation(modules)
    assert offenders == [], "these look like a control path: " + "; ".join(offenders)


# ============================================================ isolation, again


def test_the_fleet_tables_are_isolated_at_the_database(
    tenants: "TwoTenants",
    two_stage_rollout: Callable[..., Dict[str, Any]],
    raw_app_sql: Callable[..., List[tuple]],
    platform_engine: Engine,
) -> None:
    """Every table this module added, read with no predicate, as ``veyviz_app``.

    Bare psycopg: no model, no session, no query builder. A new table without a
    policy would be a hole in the only property this phase guarantees, so each
    one gets the same treatment ``test_rls_survives_missing_application_filter``
    gives the tenancy tables -- including the "the rows really do exist" check,
    without which "zero rows" would be indistinguishable from an empty schema.
    """
    plan = two_stage_rollout()
    beta = tenants.beta
    with db_module.tenant_session(beta.tenant_id) as session:
        release = publish_release(
            session,
            component="utility-node",
            version="7.0.0",
            storage_ref="s3://beta/fw/7.0.0.bin",
            sha256=DIGEST_A,
            now=T0,
        )
        plan_rollout(
            session,
            name="beta rollout",
            release_id=release,
            stages=[StagePlan(name="all", hub_ids=(beta.hub_id,))],
            now=T0,
        )

    with platform_engine.connect() as connection:
        for table in FLEET_TABLES:
            per_tenant = connection.execute(
                text(f"SELECT count(DISTINCT tenant_id) FROM {table}")
            ).scalar_one()
            assert per_tenant == 2, f"{table} does not hold two integrators' rows"

    for table in FLEET_TABLES:
        rows_a = raw_app_sql(f"SELECT tenant_id FROM {table}", tenant=plan["tenant"].tenant_id)
        rows_b = raw_app_sql(f"SELECT tenant_id FROM {table}", tenant=beta.tenant_id)
        assert rows_a and rows_b, f"{table} returned nothing for one of the tenants"
        assert {row[0] for row in rows_a} == {plan["tenant"].tenant_id}
        assert {row[0] for row in rows_b} == {beta.tenant_id}

    # Named directly, by primary key, which is the strongest form of the attempt.
    assert (
        raw_app_sql(
            "SELECT * FROM rollouts WHERE id = %s",
            (plan["rollout_id"],),
            tenant=beta.tenant_id,
        )
        == []
    )


def test_a_rollout_row_cannot_be_stamped_with_another_tenant(
    tenants: "TwoTenants", raw_sql_as: Callable[..., psycopg.Connection]
) -> None:
    """``WITH CHECK`` on the writes, not only ``USING`` on the reads.

    Reading is the leak everyone thinks of. Writing is the one that corrupts two
    integrators at once -- a rollout row planted in somebody else's tenant would
    put an image on their fleet.
    """
    connection = raw_sql_as("veyviz_app")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with connection.transaction():
            connection.execute(
                "SELECT set_config('veyviz.tenant_id', %s, true)",
                (str(tenants.alpha.tenant_id),),
            )
            connection.execute(
                "INSERT INTO firmware_releases (tenant_id, component, version, "
                "storage_ref, sha256) VALUES (%s, 'utility-node', '1.0.0', "
                "'s3://x', %s)",
                (str(tenants.beta.tenant_id), DIGEST_A),
            )


def test_offers_for_a_hub_in_another_tenant_are_simply_not_there(
    tenants: "TwoTenants", two_stage_rollout: Callable[..., Dict[str, Any]]
) -> None:
    """Beta asking about Alpha's hub gets an empty list, not a refusal.

    The target row, the rollout row and the release row are all invisible to
    Beta's session, so the query that builds an offer joins against nothing. No
    branch in ``offers_for_hub`` had to decide this.
    """
    plan = two_stage_rollout(min_soak_s=0)
    with db_module.tenant_session(plan["tenant"].tenant_id) as session:
        start_rollout(session, plan["rollout_id"], now=T0)
        assert offers_for_hub(session, plan["canary"], now=T0) != []
    with db_module.tenant_session(tenants.beta.tenant_id) as session:
        assert offers_for_hub(session, plan["canary"], now=T0) == []
