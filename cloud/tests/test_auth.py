"""Identity, the seven roles, and the tenant boundary as seen from the wire.

HOW TO READ THESE TESTS
-----------------------
Two layers are under test and they are deliberately not mixed up.

*The HTTP layer* is exercised through a real ``TestClient`` against a real
FastAPI app wired from the real routers, talking to a real PostgreSQL. Nothing is
mocked -- there is no fake session, no stub principal and no patched policy,
because every one of those would let a bug in the thing being proved hide behind
a double that agrees with it.

*The database layer* is exercised through ``raw_app_sql``: a bare psycopg
connection as ``veyviz_app``, running SQL these tests wrote by hand. Every claim
of the form "tenant A cannot see this" is made there and not through the API,
because a claim made through the API could be satisfied by a ``WHERE`` clause in
``cloud/api`` -- and the whole point of this phase is that the guarantee does not
depend on one.

So the API tests answer "does the endpoint behave", and the raw-SQL assertions
sitting beside them answer "and would it still be safe if the endpoint were
wrong". The second question is the one the licensing story rests on.

THE ONE THAT MATTERS MOST
-------------------------
``test_an_expired_guest_is_denied_at_the_next_request``. A guest signs in while
their window is open, holds a syntactically perfect token, and the window closes.
Nothing runs. No sweeper, no cron, no cache invalidation, no logout. Their next
request is refused, because authority is re-derived from rows that PostgreSQL
will no longer return. That is the difference between a promise and a schedule.
"""

from __future__ import annotations

import ast
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Dict, Iterator, List, Optional

import httpx
import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine

from cloud import db as db_module
from cloud.api import auth as auth_module
from cloud.api import branding as branding_module
from cloud.api import tenants as tenants_module
from cloud.api.auth import (
    CAPABILITIES,
    GRANTABLE_BY,
    AuthSettings,
    InvalidToken,
    configure_auth,
    hash_password,
    issue_token,
    read_token,
    verify_password,
)
from cloud.db import ADMIN_ROLE, APP_ROLE
from cloud.models import Role, RoleAssignment, ScopeType, Site, User

if TYPE_CHECKING:  # Annotations only; importing conftest at runtime would give
    # this module a second copy of it under a different name.
    from cloud.tests.conftest import SeededTenant, TwoTenants

#: PBKDF2 rounds while testing. Production uses 210 000; a login there costs a
#: fifth of a second and that is the point of it. Paying that a hundred times in
#: a suite buys nothing -- the stored hash carries its own round count, so this
#: exercises exactly the same code path at a cost that keeps the suite runnable.
TEST_ROUNDS = 1_000


# ------------------------------------------------------------------- fixtures


@pytest.fixture()
def signing_secret() -> bytes:
    """A fresh signing key per test.

    Generated rather than written down. There is no secret in this repository,
    including in its tests -- and a per-test key also means a token minted in one
    test is worthless in another, which is a property worth having by accident.
    """
    return secrets.token_bytes(32)


@pytest.fixture()
def auth_settings(signing_secret: bytes) -> Iterator[AuthSettings]:
    """Install test auth settings and put back whatever was there."""
    previous = auth_module.current_auth_settings()
    settings = configure_auth(
        AuthSettings(
            secret=signing_secret,
            token_ttl_s=3600,
            pbkdf2_iterations=TEST_ROUNDS,
        )
    )
    try:
        yield settings
    finally:
        configure_auth(previous)


@pytest.fixture()
def api(auth_settings: AuthSettings) -> FastAPI:
    """The identity surface, assembled exactly as a deployment would assemble it."""
    app = FastAPI(title="veyviz-cloud-identity")
    app.include_router(auth_module.router)
    app.include_router(tenants_module.router)
    app.include_router(branding_module.router)
    return app


@pytest.fixture()
def client(api: FastAPI) -> Iterator[TestClient]:
    with TestClient(api) as test_client:
        yield test_client


@pytest.fixture()
def make_person(auth_settings: AuthSettings) -> Callable[..., uuid.UUID]:
    """``make_person(tenant, email=..., password=..., role=...)`` -> user id.

    Seeding goes through the platform session, like every other fixture in this
    suite: creating a person is provisioning, and using the app role to seed
    would make the fixture depend on the thing under test.
    """

    def _make(
        tenant: "SeededTenant",
        *,
        email: str,
        password: Optional[str] = None,
        role: Optional[Role] = Role.OWNER,
        scope_type: ScopeType = ScopeType.TENANT,
        scope_id: Optional[uuid.UUID] = None,
        valid_from: Optional[datetime] = None,
        valid_until: Optional[datetime] = None,
        display_name: str = "Test Person",
        is_active: bool = True,
    ) -> uuid.UUID:
        with db_module.platform_session() as session:
            user = User(
                tenant_id=tenant.tenant_id,
                email=email,
                display_name=display_name,
                is_active=is_active,
                password_hash=(
                    hash_password(password, iterations=TEST_ROUNDS)
                    if password
                    else None
                ),
            )
            session.add(user)
            session.flush()
            if role is not None:
                session.add(
                    RoleAssignment(
                        tenant_id=tenant.tenant_id,
                        user_id=user.id,
                        role=role,
                        scope_type=scope_type,
                        scope_id=scope_id,
                        valid_from=valid_from or datetime.now(timezone.utc),
                        valid_until=valid_until,
                    )
                )
                session.flush()
            return user.id

    return _make


def _login(
    client: TestClient, slug: str, email: str, password: str
) -> httpx.Response:
    return client.post(
        "/v1/auth/login", json={"slug": slug, "email": email, "password": password}
    )


def _token(client: TestClient, slug: str, email: str, password: str) -> str:
    response = _login(client, slug, email, password)
    assert response.status_code == 200, response.text
    return str(response.json()["token"])


def _bearer(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ================================================================ signing in


def test_login_returns_a_session_and_the_tenants_branding(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
) -> None:
    """The app is handed its integrator's colours at the moment it signs in.

    That is the phase requirement -- "branding served to the app at login" -- and
    it is served from the same response so that a phone never has to render a
    generic screen while a second request is in flight.
    """
    user_id = make_person(
        tenants.alpha, email="admin@alpha.example", password="a-long-test-password"
    )
    response = _login(client, "alpha", "admin@alpha.example", "a-long-test-password")
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["token_type"] == "bearer"
    assert body["principal"]["user_id"] == str(user_id)
    assert body["principal"]["roles"] == ["owner"]
    assert body["branding"]["slug"] == "alpha"
    assert body["branding"]["display_name"] == tenants.alpha.name
    assert body["branding"]["support_email"] == "support@alpha.example"
    assert body["branding"]["primary_color"].startswith("#")

    # The token verifies, and it names the tenant the server chose -- not one the
    # client asked for; the request carried a slug and nothing else.
    claims = read_token(body["token"])
    assert claims.tenant_id == tenants.alpha.tenant_id
    assert claims.user_id == user_id

    # And the login was recorded on the row.
    with db_module.platform_session() as session:
        assert session.get(User, user_id).last_login_at is not None


def test_login_refuses_every_wrong_answer_the_same_way(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
) -> None:
    """Unknown integrator, unknown person, wrong password: one message, one code.

    A login form that distinguishes them is an enumeration tool. "No such
    integrator" tells an attacker which slugs are real; "no such person" tells
    them which addresses have accounts at a named integrator, which is worth
    money to whoever buys lists.
    """
    make_person(tenants.alpha, email="head@alpha.example", password="the-right-one")

    answers = [
        _login(client, "no-such-integrator", "head@alpha.example", "the-right-one"),
        _login(client, "alpha", "nobody@alpha.example", "the-right-one"),
        _login(client, "alpha", "head@alpha.example", "the-wrong-one"),
    ]
    for response in answers:
        assert response.status_code == 401
    details = {response.json()["detail"] for response in answers}
    assert len(details) == 1, f"login leaked which guess was closer: {details}"


def test_two_integrators_may_share_an_address_without_sharing_a_person(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
) -> None:
    """The same human at two integrators is two rows, two passwords, two people.

    Merging them would create one identity spanning the isolation boundary, and
    every such identity is a hole in it: the moment a session can be "the same
    user" in two tenants, the tenant stops being derivable from the login.
    """
    shared = "chandran@example.com"
    alpha_user = make_person(tenants.alpha, email=shared, password="alpha-password-1")
    beta_user = make_person(tenants.beta, email=shared, password="beta-password-22")
    assert alpha_user != beta_user

    # Each password works only at its own integrator.
    assert _login(client, "alpha", shared, "alpha-password-1").status_code == 200
    assert _login(client, "beta", shared, "beta-password-22").status_code == 200
    assert _login(client, "alpha", shared, "beta-password-22").status_code == 401
    assert _login(client, "beta", shared, "alpha-password-1").status_code == 401

    at_alpha = _login(client, "alpha", shared, "alpha-password-1").json()
    at_beta = _login(client, "beta", shared, "beta-password-22").json()
    assert at_alpha["principal"]["user_id"] == str(alpha_user)
    assert at_beta["principal"]["user_id"] == str(beta_user)
    assert at_alpha["branding"]["slug"] == "alpha"
    assert at_beta["branding"]["slug"] == "beta"


# ==================================================== the tenant of a request


def test_the_tenant_of_a_request_comes_from_the_token(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
    platform_engine: Engine,
) -> None:
    """Two integrators, one table, one listing. And a 404 for the other's ids.

    ``GET /v1/tenant/users`` has no tenant parameter of any kind -- no path
    segment, no query string, no body. There is nowhere for a caller to say which
    integrator they want, which is the design: the answer is decided by the token
    they present.
    """
    admin = make_person(
        tenants.alpha,
        email="admin@alpha.example",
        password="a-long-test-password",
        role=Role.TENANT_ADMIN,
    )
    stranger = make_person(
        tenants.beta, email="admin@beta.example", password="another-password"
    )
    token = _token(client, "alpha", "admin@alpha.example", "a-long-test-password")

    listed = client.get("/v1/tenant/users", headers=_bearer(token))
    assert listed.status_code == 200
    ids = {row["id"] for row in listed.json()}
    assert str(admin) in ids
    assert str(tenants.alpha.owner_user_id) in ids
    assert str(stranger) not in ids
    assert str(tenants.beta.owner_user_id) not in ids

    # Those rows are really there -- otherwise "not listed" would be satisfied by
    # an empty database and this test would prove nothing.
    with platform_engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT count(*) FROM users WHERE tenant_id = :t"),
                {"t": tenants.beta.tenant_id},
            ).scalar_one()
            == 2
        )

    # Naming another integrator's user id directly is a 404, not a 403: the row
    # does not exist as far as this connection is concerned, so the ordinary
    # not-found path runs and there is no branch anyone could forget to write.
    assert client.get(f"/v1/tenant/users/{stranger}", headers=_bearer(token)).status_code == 404
    assert client.get("/v1/tenant", headers=_bearer(token)).json()["name"] == tenants.alpha.name


def test_a_tenant_id_in_a_request_body_is_refused(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
    platform_engine: Engine,
) -> None:
    """A ``tenant_id`` in a body is an attacker's field, and it is a 422.

    Ignoring it silently would be nearly as safe and much worse: the attempt
    would leave no trace, and the next person to add a field would have no reason
    to think the body was ever hostile. Refusing loudly puts it in a log.
    """
    make_person(
        tenants.alpha,
        email="admin@alpha.example",
        password="a-long-test-password",
        role=Role.TENANT_ADMIN,
    )
    token = _token(client, "alpha", "admin@alpha.example", "a-long-test-password")

    planted = client.post(
        "/v1/tenant/users",
        headers=_bearer(token),
        json={
            "email": "planted@beta.example",
            "display_name": "Planted",
            "tenant_id": str(tenants.beta.tenant_id),
        },
    )
    assert planted.status_code == 422

    # Login is the same: the body names a slug and nothing else.
    forged_login = client.post(
        "/v1/auth/login",
        json={
            "slug": "alpha",
            "email": "admin@alpha.example",
            "password": "a-long-test-password",
            "tenant_id": str(tenants.beta.tenant_id),
        },
    )
    assert forged_login.status_code == 422

    # Nothing was written anywhere, least of all into the other integrator.
    with platform_engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT count(*) FROM users WHERE tenant_id = :t"),
                {"t": tenants.beta.tenant_id},
            ).scalar_one()
            == 1
        )


def test_a_write_stamped_with_another_tenant_is_refused_by_the_database(
    tenants: "TwoTenants", raw_sql_as: Callable[..., psycopg.Connection]
) -> None:
    """The layer under the endpoint, tested without the endpoint.

    Suppose every check in ``cloud/api`` were deleted and a handler wrote a user
    row with a ``tenant_id`` taken straight from a request body. This is what
    happens: the ``WITH CHECK`` half of ``tenant_isolation`` refuses the insert.
    No SQLAlchemy, no model, no router is in the path here on purpose.
    """
    connection = raw_sql_as(APP_ROLE)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with connection.transaction():
            connection.execute(
                "SELECT set_config('veyviz.tenant_id', %s, true)",
                (str(tenants.alpha.tenant_id),),
            )
            connection.execute(
                "INSERT INTO users (tenant_id, email, display_name) "
                "VALUES (%s, 'planted@beta.example', 'Planted')",
                (str(tenants.beta.tenant_id),),
            )


# ========================================================== tokens themselves


def test_a_tampered_or_foreign_token_is_refused(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
    signing_secret: bytes,
) -> None:
    """Every way of holding a token you were not given, one message back."""
    make_person(tenants.alpha, email="head@alpha.example", password="a-long-password")
    token = _token(client, "alpha", "head@alpha.example", "a-long-password")
    prefix, payload, signature = token.split(".")

    forgeries = [
        "",
        "garbage",
        f"{prefix}.{payload}",
        # A payload the holder rewrote, keeping the old signature.
        f"{prefix}.{payload[:-4]}AAAA.{signature}",
        # The right payload, a signature bit flipped.
        f"{prefix}.{payload}.{signature[:-4]}AAAA",
        # A well-formed token signed with somebody else's key: the shape of an
        # attacker who has read this repository and knows the format exactly.
        issue_token(
            tenant_id=tenants.alpha.tenant_id,
            user_id=tenants.alpha.owner_user_id,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            settings=AuthSettings(secret=secrets.token_bytes(32)),
        ),
        # A different token version, which must be rejected rather than guessed.
        "veyviz9." + payload + "." + signature,
    ]
    for forged in forgeries:
        response = client.get("/v1/auth/me", headers=_bearer(forged))
        assert response.status_code == 401, f"{forged[:32]!r} was accepted"

    assert client.get("/v1/auth/me").status_code == 401
    assert client.get("/v1/auth/me", headers=_bearer(token)).status_code == 200


def test_an_expired_token_is_refused(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
    auth_settings: AuthSettings,
) -> None:
    """An expiry in the past is a 401, leeway included."""
    user_id = make_person(
        tenants.alpha, email="head@alpha.example", password="a-long-password"
    )
    stale = issue_token(
        tenant_id=tenants.alpha.tenant_id,
        user_id=user_id,
        expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        settings=auth_settings,
    )
    assert client.get("/v1/auth/me", headers=_bearer(stale)).status_code == 401
    with pytest.raises(InvalidToken):
        read_token(stale, settings=auth_settings)


def test_a_token_whose_tenant_and_user_disagree_is_refused(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
    auth_settings: AuthSettings,
    platform_engine: Engine,
) -> None:
    """A *correctly signed* token naming the wrong pair still gets nothing.

    This is the insider case rather than the forger's: imagine a future bug that
    mints a token with one tenant's id and another tenant's user. The signature
    is genuine, so nothing in the crypto notices. What stops it is that the user
    lookup runs inside the tenant named by the token, and a user belonging to
    somebody else is simply not there. Isolation, not validation, is what refuses
    it.
    """
    alpha_user = make_person(
        tenants.alpha, email="head@alpha.example", password="a-long-password"
    )
    mismatched = issue_token(
        tenant_id=tenants.beta.tenant_id,
        user_id=alpha_user,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        settings=auth_settings,
    )
    # The signature is real: the token verifies, and still buys nothing.
    assert read_token(mismatched, settings=auth_settings).user_id == alpha_user
    assert client.get("/v1/auth/me", headers=_bearer(mismatched)).status_code == 401

    # Meanwhile the user genuinely exists -- in the other tenant.
    with platform_engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT tenant_id FROM users WHERE id = :i"), {"i": alpha_user}
            ).scalar_one()
            == tenants.alpha.tenant_id
        )


# ============================================== the guest, and the clock


def test_an_expired_guest_is_denied_at_the_next_request(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
    raw_app_sql: Callable[..., List[tuple]],
    platform_engine: Engine,
) -> None:
    """A guest whose window closes is refused on their next call. Nothing ran.

    This is the contract's requirement stated as an HTTP behaviour: "a Guest
    whose window has closed must be denied by the same mechanism, not by a cron
    job that might not have run". Here there is no job to run and no cache to
    invalidate. The token is untouched and still verifies; what changed is that
    ``role_assignments_effective`` no longer returns the row, so the request
    re-derives zero grants and zero grants is a denial.

    The closing is done by moving ``valid_until`` into the past through the
    platform session -- the equivalent of the clock advancing -- and the proof
    that the *database* is the one refusing is the raw-SQL pair at the end: the
    superuser still sees the row, ``veyviz_app`` does not.
    """
    # Issued two hours ago so that closing the window below stays inside
    # ``valid_until > valid_from`` -- the database refuses a window that ends
    # before it began, which is the constraint doing its job on the fixture.
    opened_at = datetime.now(timezone.utc) - timedelta(hours=2)
    guest = make_person(
        tenants.alpha,
        email="weekend@alpha.example",
        password="a-long-guest-password",
        role=Role.GUEST,
        scope_type=ScopeType.SITE,
        scope_id=tenants.alpha.site_id,
        valid_from=opened_at,
        valid_until=datetime.now(timezone.utc) + timedelta(hours=2),
    )
    token = _token(client, "alpha", "weekend@alpha.example", "a-long-guest-password")

    inside = client.get("/v1/auth/me", headers=_bearer(token))
    assert inside.status_code == 200, inside.text
    assert inside.json()["roles"] == ["guest"]

    # The window closes. Nothing else happens: no sweeper, no logout, no restart.
    with db_module.platform_session() as session:
        assignment = (
            session.query(RoleAssignment)
            .filter(RoleAssignment.user_id == guest)
            .one()
        )
        assignment.valid_until = datetime.now(timezone.utc) - timedelta(seconds=1)

    assert client.get("/v1/auth/me", headers=_bearer(token)).status_code == 401
    # And they cannot get a new session either.
    assert (
        _login(client, "alpha", "weekend@alpha.example", "a-long-guest-password").status_code
        == 401
    )

    # The refusal is the database's. The row still exists; the app role cannot
    # see it, and no application filter was involved in that.
    with platform_engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT count(*) FROM role_assignments WHERE user_id = :u"),
                {"u": guest},
            ).scalar_one()
            == 1
        )
    assert (
        raw_app_sql(
            "SELECT id FROM role_assignments WHERE user_id = %s",
            (guest,),
            tenant=tenants.alpha.tenant_id,
        )
        == []
    )


def test_a_guest_token_never_outlives_the_pass(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
) -> None:
    """A pass closing in ten minutes does not mint a twelve-hour credential.

    Belt to the braces above: the enforcement is the per-request re-derivation,
    but handing out a token that is syntactically valid long after the visit
    ended is sloppy in a way that shows up in somebody's browser storage.
    """
    closes_at = datetime.now(timezone.utc) + timedelta(minutes=10)
    make_person(
        tenants.alpha,
        email="short@alpha.example",
        password="a-long-guest-password",
        role=Role.GUEST,
        scope_type=ScopeType.SITE,
        scope_id=tenants.alpha.site_id,
        valid_until=closes_at,
    )
    body = _login(client, "alpha", "short@alpha.example", "a-long-guest-password").json()
    expires_at = datetime.fromisoformat(body["expires_at"])
    assert expires_at <= closes_at + timedelta(seconds=1)


def test_a_revoked_grant_denies_the_very_next_request(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
    platform_engine: Engine,
) -> None:
    """Revocation is immediate, and it is why there is no logout endpoint.

    A stateless token cannot be recalled. Ending somebody's access is therefore
    an edit to the grant, which takes effect through the same policy that expires
    a guest -- on their next request, with nothing scheduled.
    """
    make_person(
        tenants.alpha,
        email="owner2@alpha.example",
        password="a-long-test-password",
        role=Role.OWNER,
    )
    make_person(
        tenants.alpha,
        email="carer@alpha.example",
        password="a-long-carer-password",
        role=Role.CARETAKER,
        scope_type=ScopeType.SITE,
        scope_id=tenants.alpha.site_id,
    )
    owner_token = _token(client, "alpha", "owner2@alpha.example", "a-long-test-password")
    helper_token = _token(client, "alpha", "carer@alpha.example", "a-long-carer-password")
    assert client.get("/v1/auth/me", headers=_bearer(helper_token)).status_code == 200

    grants = client.get("/v1/tenant/grants", headers=_bearer(owner_token)).json()
    target = next(g for g in grants if g["role"] == "caretaker")
    revoked = client.delete(
        f"/v1/tenant/grants/{target['id']}", headers=_bearer(owner_token)
    )
    assert revoked.status_code == 204

    assert client.get("/v1/auth/me", headers=_bearer(helper_token)).status_code == 401

    # The row was not deleted: it is the evidence that somebody had access
    # between two instants, and an audit needs it.
    with platform_engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT revoked_at IS NOT NULL FROM role_assignments WHERE id = :i"),
                {"i": target["id"]},
            ).scalar_one()
            is True
        )
    # A second revoke is a 404 -- the app role can no longer see the row at all.
    assert (
        client.delete(
            f"/v1/tenant/grants/{target['id']}", headers=_bearer(owner_token)
        ).status_code
        == 404
    )


def test_a_deactivated_person_cannot_use_a_token_they_already_hold(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
) -> None:
    """Switching somebody off takes effect now, not at their token's expiry."""
    make_person(
        tenants.alpha,
        email="admin@alpha.example",
        password="a-long-test-password",
        role=Role.TENANT_ADMIN,
    )
    family = make_person(
        tenants.alpha,
        email="son@alpha.example",
        password="a-long-family-password",
        role=Role.FAMILY,
    )
    admin_token = _token(client, "alpha", "admin@alpha.example", "a-long-test-password")
    family_token = _token(client, "alpha", "son@alpha.example", "a-long-family-password")
    assert client.get("/v1/auth/me", headers=_bearer(family_token)).status_code == 200

    off = client.patch(
        f"/v1/tenant/users/{family}",
        headers=_bearer(admin_token),
        json={"is_active": False},
    )
    assert off.status_code == 200
    assert off.json()["is_active"] is False
    assert client.get("/v1/auth/me", headers=_bearer(family_token)).status_code == 401


# ================================================================ the seven roles


def test_the_seven_roles_are_exactly_the_contract() -> None:
    """Owner, Family, Guest, Caretaker, Installer, Technician, TenantAdmin.

    Asserted against three tables at once, because a role that exists in the
    enum, has no entry in :data:`CAPABILITIES` and no entry in
    :data:`GRANTABLE_BY` is a role that silently does nothing -- the worst of the
    three failure modes, since it looks assignable in a console.
    """
    contract = {
        "owner",
        "family",
        "guest",
        "caretaker",
        "installer",
        "technician",
        "tenant_admin",
    }
    assert {role.value for role in Role} == contract
    assert {role.value for role in CAPABILITIES} == contract
    assert {role.value for role in GRANTABLE_BY} == contract
    # Only the integrator's own administrator may create the integrator's own
    # staff. If this ever loosens, it should loosen in a diff somebody read.
    for role, grantable in GRANTABLE_BY.items():
        if role is not Role.TENANT_ADMIN:
            assert Role.TENANT_ADMIN not in grantable
            assert Role.INSTALLER not in grantable
            assert Role.TECHNICIAN not in grantable


def test_the_role_catalogue_is_served_to_a_console(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
) -> None:
    """A grant form should be rendered from the server's role model, not a copy."""
    make_person(
        tenants.alpha,
        email="admin@alpha.example",
        password="a-long-test-password",
        role=Role.TENANT_ADMIN,
    )
    token = _token(client, "alpha", "admin@alpha.example", "a-long-test-password")
    catalogue = client.get("/v1/auth/roles", headers=_bearer(token))
    assert catalogue.status_code == 200
    entries = {entry["role"]: entry for entry in catalogue.json()}
    assert len(entries) == 7
    assert entries["guest"]["capabilities"] == []
    assert set(entries["tenant_admin"]["may_grant"]) == {role.value for role in Role}


def test_a_role_without_a_capability_is_a_403(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
) -> None:
    """Family can see which integrator they belong to and nothing about people."""
    make_person(
        tenants.alpha,
        email="son@alpha.example",
        password="a-long-family-password",
        role=Role.FAMILY,
    )
    token = _token(client, "alpha", "son@alpha.example", "a-long-family-password")
    assert client.get("/v1/tenant", headers=_bearer(token)).status_code == 200
    assert client.get("/v1/tenant/users", headers=_bearer(token)).status_code == 403
    assert client.patch(
        "/v1/tenant", headers=_bearer(token), json={"name": "Renamed"}
    ).status_code == 403


def test_a_guest_can_authenticate_and_do_nothing_else(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
) -> None:
    """A weekend visitor is a principal, not a member of the household."""
    make_person(
        tenants.alpha,
        email="visitor@alpha.example",
        password="a-long-guest-password",
        role=Role.GUEST,
        scope_type=ScopeType.SITE,
        scope_id=tenants.alpha.site_id,
        valid_until=datetime.now(timezone.utc) + timedelta(days=2),
    )
    token = _token(client, "alpha", "visitor@alpha.example", "a-long-guest-password")
    assert client.get("/v1/auth/me", headers=_bearer(token)).status_code == 200
    # They can see whose app they are holding, and who to ring.
    assert client.get("/v1/branding", headers=_bearer(token)).status_code == 200
    for path in ("/v1/tenant", "/v1/tenant/users", "/v1/tenant/grants"):
        assert client.get(path, headers=_bearer(token)).status_code == 403, path


# =========================================================== issuing grants


def test_only_a_tenant_admin_can_mint_the_integrators_own_staff(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
) -> None:
    """An Owner runs a household. They do not hire the integrator's engineers.

    An Owner who could issue an Installer or a Technician grant could give a
    stranger the identity that carries a WireGuard credential into other
    customers' sites, which is the whole reason those three roles are separated
    from the household ones.
    """
    make_person(
        tenants.alpha,
        email="owner2@alpha.example",
        password="a-long-owner-password",
        role=Role.OWNER,
    )
    make_person(
        tenants.alpha,
        email="admin@alpha.example",
        password="a-long-admin-password",
        role=Role.TENANT_ADMIN,
    )
    candidate = make_person(
        tenants.alpha, email="engineer@alpha.example", password=None, role=None
    )
    owner_token = _token(client, "alpha", "owner2@alpha.example", "a-long-owner-password")
    admin_token = _token(client, "alpha", "admin@alpha.example", "a-long-admin-password")

    refused = client.post(
        f"/v1/tenant/users/{candidate}/grants",
        headers=_bearer(owner_token),
        json={"role": "installer"},
    )
    assert refused.status_code == 403

    allowed = client.post(
        f"/v1/tenant/users/{candidate}/grants",
        headers=_bearer(admin_token),
        json={"role": "installer"},
    )
    assert allowed.status_code == 201, allowed.text
    assert allowed.json()["role"] == "installer"

    # And an Owner may still admit their own household.
    household = client.post(
        f"/v1/tenant/users/{candidate}/grants",
        headers=_bearer(owner_token),
        json={"role": "family"},
    )
    assert household.status_code == 201


def test_a_guest_pass_needs_a_closing_time_at_both_layers(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
    raw_sql_as: Callable[..., psycopg.Connection],
) -> None:
    """The endpoint refuses it, and so would the database if the endpoint did not.

    Two independent refusals for one rule. The API's is a readable 422; the
    database's is a CHECK constraint that no endpoint, script or manual fix-up
    can get around -- which is what makes "we forgot the expiry" a bug nobody can
    write rather than one nobody has written yet.
    """
    make_person(
        tenants.alpha,
        email="owner2@alpha.example",
        password="a-long-owner-password",
        role=Role.OWNER,
    )
    visitor = make_person(
        tenants.alpha, email="visitor@alpha.example", password=None, role=None
    )
    token = _token(client, "alpha", "owner2@alpha.example", "a-long-owner-password")

    unbounded = client.post(
        f"/v1/tenant/users/{visitor}/grants",
        headers=_bearer(token),
        json={"role": "guest", "scope_type": "site", "scope_id": str(tenants.alpha.site_id)},
    )
    assert unbounded.status_code == 422

    # The same attempt from a superuser prompt, where no endpoint is involved.
    connection = raw_sql_as("postgres")
    with pytest.raises(psycopg.errors.CheckViolation):
        with connection.transaction():
            connection.execute(
                "INSERT INTO role_assignments (tenant_id, user_id, role, scope_type, scope_id) "
                "VALUES (%s, %s, 'guest', 'site', %s)",
                (str(tenants.alpha.tenant_id), str(visitor), str(tenants.alpha.site_id)),
            )

    bounded = client.post(
        f"/v1/tenant/users/{visitor}/grants",
        headers=_bearer(token),
        json={
            "role": "guest",
            "scope_type": "site",
            "scope_id": str(tenants.alpha.site_id),
            "valid_until": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
        },
    )
    assert bounded.status_code == 201, bounded.text


def test_an_owner_cannot_issue_outside_their_own_scope(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
) -> None:
    """Authority to issue a role and reach over a scope must be one grant.

    The Owner here is scoped to one site. They may admit a caretaker to that
    site; they may not widen the grant to the whole account, nor point it at the
    other site in the same account. Widening upward is exactly how a caretaker
    for one flat becomes a caretaker for the block.
    """
    with db_module.platform_session() as session:
        second = Site(
            tenant_id=tenants.alpha.tenant_id,
            account_id=tenants.alpha.account_id,
            name="Second House",
        )
        session.add(second)
        session.flush()
        second_site_id = second.id

    make_person(
        tenants.alpha,
        email="sitehead@alpha.example",
        password="a-long-owner-password",
        role=Role.OWNER,
        scope_type=ScopeType.SITE,
        scope_id=tenants.alpha.site_id,
    )
    helper = make_person(
        tenants.alpha, email="carer@alpha.example", password=None, role=None
    )
    token = _token(client, "alpha", "sitehead@alpha.example", "a-long-owner-password")

    within = client.post(
        f"/v1/tenant/users/{helper}/grants",
        headers=_bearer(token),
        json={
            "role": "caretaker",
            "scope_type": "site",
            "scope_id": str(tenants.alpha.site_id),
        },
    )
    assert within.status_code == 201, within.text

    for out_of_reach in (
        {"role": "caretaker", "scope_type": "site", "scope_id": str(second_site_id)},
        {
            "role": "caretaker",
            "scope_type": "account",
            "scope_id": str(tenants.alpha.account_id),
        },
        {"role": "caretaker", "scope_type": "tenant"},
    ):
        response = client.post(
            f"/v1/tenant/users/{helper}/grants",
            headers=_bearer(token),
            json=out_of_reach,
        )
        assert response.status_code == 403, f"{out_of_reach} was allowed: {response.text}"


def test_a_scope_belonging_to_another_integrator_is_a_404(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
    platform_engine: Engine,
) -> None:
    """Holding the other integrator's site id buys nothing -- it is not there.

    No comparison of tenant ids happens in the handler. ``session.get(Site, id)``
    returns ``None`` because the policy did not return the row, and the ordinary
    not-found path runs.
    """
    make_person(
        tenants.alpha,
        email="admin@alpha.example",
        password="a-long-admin-password",
        role=Role.TENANT_ADMIN,
    )
    guest = make_person(
        tenants.alpha, email="visitor@alpha.example", password=None, role=None
    )
    token = _token(client, "alpha", "admin@alpha.example", "a-long-admin-password")

    with platform_engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT count(*) FROM sites WHERE id = :i"),
                {"i": tenants.beta.site_id},
            ).scalar_one()
            == 1
        ), "beta's site must exist or this test proves nothing"

    response = client.post(
        f"/v1/tenant/users/{guest}/grants",
        headers=_bearer(token),
        json={
            "role": "guest",
            "scope_type": "site",
            "scope_id": str(tenants.beta.site_id),
            "valid_until": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        },
    )
    assert response.status_code == 404


def test_a_tenant_cannot_revoke_its_last_administrator(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
) -> None:
    """Locking a tenant out needs a superuser, and no handler may reach one.

    ``cloud.db.platform_session`` bypasses every policy and is deliberately not
    callable from a request. So the one operation that could make a tenant
    unrecoverable is the one that gets a guard.
    """
    admin = make_person(
        tenants.alpha,
        email="admin@alpha.example",
        password="a-long-admin-password",
        role=Role.TENANT_ADMIN,
    )
    token = _token(client, "alpha", "admin@alpha.example", "a-long-admin-password")
    grants = client.get("/v1/tenant/grants", headers=_bearer(token)).json()
    own = next(g for g in grants if g["role"] == "tenant_admin")

    assert (
        client.delete(f"/v1/tenant/grants/{own['id']}", headers=_bearer(token)).status_code
        == 409
    )
    assert (
        client.patch(
            f"/v1/tenant/users/{admin}",
            headers=_bearer(token),
            json={"is_active": False},
        ).status_code
        == 409
    )

    # With a second administrator in place, the first may step down.
    make_person(
        tenants.alpha,
        email="admin2@alpha.example",
        password="a-long-admin-password",
        role=Role.TENANT_ADMIN,
    )
    assert (
        client.delete(f"/v1/tenant/grants/{own['id']}", headers=_bearer(token)).status_code
        == 204
    )



def test_a_duplicate_address_inside_one_tenant_is_a_409(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
    platform_engine: Engine,
) -> None:
    """Two people at one integrator cannot share an address, and the failure is clean.

    Worth its own test for the *transaction*, not the status code: the handler
    rolls the request's session back before answering, and a rollback ends the
    transaction that carries the tenant context. If that unwind were wrong, the
    next thing to touch the session would run with no tenant set -- reading
    nothing, or failing a WITH CHECK for reasons that look nothing like the
    cause.

    Case-insensitively, too: ``Head@Alpha.example`` is the same person.
    """
    make_person(
        tenants.alpha,
        email="admin@alpha.example",
        password="a-long-admin-password",
        role=Role.TENANT_ADMIN,
    )
    token = _token(client, "alpha", "admin@alpha.example", "a-long-admin-password")

    first = client.post(
        "/v1/tenant/users",
        headers=_bearer(token),
        json={"email": "newcomer@alpha.example", "display_name": "Newcomer"},
    )
    assert first.status_code == 201, first.text

    for clash in ("newcomer@alpha.example", "NewComer@Alpha.example"):
        again = client.post(
            "/v1/tenant/users",
            headers=_bearer(token),
            json={"email": clash, "display_name": "Impostor"},
        )
        assert again.status_code == 409, again.text

    # The same address at the other integrator is a different person entirely.
    with platform_engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT count(*) FROM users WHERE lower(email) = 'newcomer@alpha.example'")
            ).scalar_one()
            == 1
        )

    # And the connection is still usable afterwards, with its tenant intact.
    listed = client.get("/v1/tenant/users", headers=_bearer(token))
    assert listed.status_code == 200
    assert {row["email"] for row in listed.json()} >= {"newcomer@alpha.example"}

# ============================================================ stored credentials


def test_no_response_body_carries_a_stored_credential(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
    platform_engine: Engine,
) -> None:
    """Walk the real responses and look for the real hash.

    Not a review of the schemas -- the schemas are checked by not having the
    field -- but a check of what actually goes over the wire, including the parts
    a future ``response_model=None`` or a debugging ``dict(user.__dict__)`` would
    add. The hub's ``agent_token_hash`` is searched for by the same walk.
    """
    make_person(
        tenants.alpha,
        email="admin@alpha.example",
        password="a-long-admin-password",
        role=Role.TENANT_ADMIN,
    )
    token = _token(client, "alpha", "admin@alpha.example", "a-long-admin-password")

    with platform_engine.connect() as connection:
        stored_hash = connection.execute(
            text("SELECT password_hash FROM users WHERE email = 'admin@alpha.example'")
        ).scalar_one()
    assert stored_hash, "the fixture must have stored a hash for this to mean anything"

    bodies = [
        _login(client, "alpha", "admin@alpha.example", "a-long-admin-password").text,
        client.get("/v1/auth/me", headers=_bearer(token)).text,
        client.get("/v1/tenant", headers=_bearer(token)).text,
        client.get("/v1/tenant/users", headers=_bearer(token)).text,
        client.get(
            f"/v1/tenant/users/{tenants.alpha.owner_user_id}", headers=_bearer(token)
        ).text,
        client.get("/v1/tenant/grants", headers=_bearer(token)).text,
        client.get("/v1/branding/alpha").text,
        client.get("/v1/branding", headers=_bearer(token)).text,
    ]
    for body in bodies:
        assert "password_hash" not in body
        assert "agent_token_hash" not in body
        assert stored_hash not in body
        assert "a-long-admin-password" not in body

    # The OpenAPI document is a response body too. Checked by walking the
    # declared properties rather than the raw text, because a docstring is
    # allowed to say the words "password_hash" and a schema is not.
    schemas = client.get("/openapi.json").json()["components"]["schemas"]
    for name, schema in schemas.items():
        properties = set(schema.get("properties", {}))
        assert "password_hash" not in properties, name
        assert "agent_token_hash" not in properties, name


def test_password_hashes_are_salted_and_verify(auth_settings: AuthSettings) -> None:
    """The primitive on its own: same password, two hashes, both verify.

    A scheme that produced the same string for the same password would let a
    dump be sorted into "these forty people share a password" without any
    cracking at all.
    """
    first = hash_password("a-long-test-password", iterations=TEST_ROUNDS)
    second = hash_password("a-long-test-password", iterations=TEST_ROUNDS)
    assert first != second
    assert first.startswith("pbkdf2_sha256$")
    assert verify_password("a-long-test-password", first)
    assert verify_password("a-long-test-password", second)
    assert not verify_password("a-long-test-passwore", first)
    # A person with no password cannot be signed in as, and neither can a row
    # whose hash somebody truncated.
    assert not verify_password("anything", None)
    assert not verify_password(None, first)
    assert not verify_password("anything", "not-a-hash")
    assert not verify_password("anything", "argon2$1$2$3")


def test_a_short_signing_secret_is_refused() -> None:
    """A key that is not a key fails at configuration, not at the first forgery."""
    with pytest.raises(ValueError):
        AuthSettings(secret=b"short")



def test_the_console_connection_is_no_less_isolated(
    tenants: "TwoTenants", raw_app_sql: Callable[..., List[tuple]]
) -> None:
    """``veyviz_admin_app`` sees more *time*, and not one row more *tenant*.

    Revoking a grant is issued on that connection, because PostgreSQL will not
    let a role write a row it may no longer read and ``revoked_at`` is exactly
    that edit (see :func:`cloud.api.auth.tenant_admin_session`). "We used a
    different database login for that write" is the kind of sentence that hides
    a privilege escalation, so the claim is tested rather than asserted in a
    comment: same policies, same GUC, same refusal at the tenant boundary.
    """
    alpha, beta = tenants.alpha, tenants.beta

    # Not a superuser and cannot bypass RLS -- without this, everything below
    # would pass for the wrong reason.
    attributes = raw_app_sql(
        "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = %s", (ADMIN_ROLE,)
    )
    assert attributes == [(False, False)]

    # Its own tenant: visible. The other integrator: not, by id or in bulk.
    assert (
        raw_app_sql(
            "SELECT id FROM accounts WHERE id = %s",
            (alpha.account_id,),
            tenant=alpha.tenant_id,
            role=ADMIN_ROLE,
        )
        != []
    )
    assert (
        raw_app_sql(
            "SELECT id FROM accounts WHERE id = %s",
            (beta.account_id,),
            tenant=alpha.tenant_id,
            role=ADMIN_ROLE,
        )
        == []
    )
    for table in ("users", "role_assignments", "hubs", "devices"):
        rows = raw_app_sql(f"SELECT tenant_id FROM {table}", tenant=alpha.tenant_id, role=ADMIN_ROLE)
        assert rows, f"{table} should have one tenant's rows for this to mean anything"
        assert {row[0] for row in rows} == {alpha.tenant_id}, table

    # And it cannot write across the boundary either.
    assert (
        raw_app_sql(
            "UPDATE role_assignments SET note = 'moved' WHERE tenant_id = %s",
            (beta.tenant_id,),
            tenant=alpha.tenant_id,
            role=ADMIN_ROLE,
        )
        == []
    )


def test_a_pass_can_be_pre_issued_for_next_week(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
    platform_engine: Engine,
) -> None:
    """A grant that has not opened yet is storable, and useless until it opens.

    Pre-issuing is real -- a guest pass for next Tuesday, an installer's visit
    booked in advance -- and the schema's INSERT policy deliberately permits any
    window. It is worth a test because the *natural* implementation breaks it:
    letting the database generate the id makes SQLAlchemy add ``RETURNING``, and
    PostgreSQL applies SELECT policies to a returned row, so a pass that is not
    in force yet comes back as a row-level-security failure on a perfectly legal
    insert.

    The second half is the more important one: issuing it early does not let
    anybody in early. The holder has no live grant, so they cannot sign in at
    all until the window opens.
    """
    make_person(
        tenants.alpha,
        email="admin@alpha.example",
        password="a-long-admin-password",
        role=Role.TENANT_ADMIN,
    )
    visitor = make_person(
        tenants.alpha,
        email="tuesday@alpha.example",
        password="a-long-visitor-password",
        role=None,
    )
    token = _token(client, "alpha", "admin@alpha.example", "a-long-admin-password")

    opens_at = datetime.now(timezone.utc) + timedelta(days=7)
    issued = client.post(
        f"/v1/tenant/users/{visitor}/grants",
        headers=_bearer(token),
        json={
            "role": "guest",
            "scope_type": "site",
            "scope_id": str(tenants.alpha.site_id),
            "valid_from": opens_at.isoformat(),
            "valid_until": (opens_at + timedelta(days=2)).isoformat(),
            "note": "arriving Tuesday",
        },
    )
    assert issued.status_code == 201, issued.text

    with platform_engine.connect() as connection:
        stored = connection.execute(
            text("SELECT count(*) FROM role_assignments WHERE user_id = :u"),
            {"u": visitor},
        ).scalar_one()
    assert stored == 1

    # Not in force: the holder cannot sign in, and the tenant's own listing of
    # live grants does not show it.
    assert (
        _login(client, "alpha", "tuesday@alpha.example", "a-long-visitor-password").status_code
        == 401
    )
    live = client.get("/v1/tenant/grants", headers=_bearer(token)).json()
    assert all(grant["role"] != "guest" for grant in live)

    # Tuesday arrives.
    with db_module.platform_session() as session:
        assignment = (
            session.query(RoleAssignment).filter(RoleAssignment.user_id == visitor).one()
        )
        assignment.valid_from = datetime.now(timezone.utc) - timedelta(minutes=1)

    arrived = _login(client, "alpha", "tuesday@alpha.example", "a-long-visitor-password")
    assert arrived.status_code == 200, arrived.text
    assert arrived.json()["principal"]["roles"] == ["guest"]

# ================================================== control never comes here

#: Words that only appear in code that drives something in a house. Matched
#: against identifiers, never against prose, so the module docstrings above may
#: discuss control freely without tripping it.
ACTUATION_WORDS = (
    "actuate",
    "relay",
    "turn_on",
    "turn_off",
    "switch_load",
    "set_state",
    "desired_state",
    "send_command",
    "press",
    "unlock",
    "open_barrier",
)

#: Path fragments a control endpoint would have. ``/v1/tenant/users`` and
#: friends contain none of them.
ACTUATION_PATHS = re.compile(
    r"(switch|relay|actuate|command|turn-on|turn-off|state|load|valve|lock|dim)",
    re.IGNORECASE,
)


def test_no_identity_endpoint_can_actuate_a_load(api: FastAPI) -> None:
    """Rule 1, checked against this package's routing table and its own AST.

    The cloud carries alerts, history and identity. If a route here could switch
    a load, a customer's thumb would be waiting on an ISP -- and the promise that
    the house works with the internet down would be false while every test still
    passed.

    Two passes. The first reads the assembled OpenAPI document, so a route added
    by any future edit to these three modules is covered without anybody
    remembering to update a list. The second parses the modules and looks at
    *identifiers only*: no function, attribute or import in this package names
    anything that drives a device, and nothing here imports ``hub`` or ``sim``,
    which is where the code that does live.
    """
    for path, operations in api.openapi()["paths"].items():
        assert not ACTUATION_PATHS.search(path), f"{path} looks like a control route"
        for method in operations:
            assert method.lower() in {"get", "post", "patch", "delete"}, (
                f"{method.upper()} {path} is not an identity operation"
            )

    package = Path(__file__).resolve().parent.parent / "api"
    for module_path in (
        package / "auth.py",
        package / "tenants.py",
        package / "branding.py",
    ):
        tree = ast.parse(module_path.read_text(encoding="utf-8"))
        identifiers: List[str] = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                identifiers.append(node.name)
            elif isinstance(node, ast.Name):
                identifiers.append(node.id)
            elif isinstance(node, ast.Attribute):
                identifiers.append(node.attr)
        imported: List[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.append(node.module or "")
        lowered = [name.lower() for name in identifiers]
        for word in ACTUATION_WORDS:
            assert word not in lowered, f"{module_path.name} names {word!r}"
        for name in imported:
            root = name.split(".", 1)[0]
            assert root not in {"hub", "sim", "firmware", "edge_vision"}, (
                f"{module_path.name} imports {name}; the cloud does not reach "
                "into the code that drives a house"
            )
