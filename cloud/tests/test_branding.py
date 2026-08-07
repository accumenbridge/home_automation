"""Per-tenant branding, and the one endpoint in this service with no login.

WHY THIS FILE EXISTS SEPARATELY FROM THE ISOLATION SUITE
--------------------------------------------------------
``tenant_branding`` is the single deliberate hole in the read isolation: its
SELECT policy is unconditional, so any ``veyviz_app`` connection can read every
integrator's storefront with no tenant context at all. That is a decision -- a
phone has to draw a logo before anybody has authenticated -- and a decision like
that needs its blast radius written down as a test rather than as a comment.

So there are two questions here, and the second matters more than the first.

1. Does the endpoint serve the right colours to the right slug?
2. **What else can the connection it runs on reach?**
   ``test_the_public_branding_path_can_read_nothing_else`` walks PostgreSQL's own
   catalogue and reads every table in the schema through exactly the posture the
   unauthenticated route uses. Every one of them comes back empty. That is the
   whole cost of the exception, measured rather than asserted, and a future
   migration that adds a table with a careless policy fails here without anybody
   remembering to update a list.

Writes are ordinary: tenant-scoped, TenantAdmin only, and the row is chosen by
the caller's signed token. There is no request field that names a tenant, and
sending one is a 422.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Callable, Dict, Iterator, List, Optional

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import ProgrammingError

from cloud import db as db_module
from cloud.api import auth as auth_module
from cloud.api import branding as branding_module
from cloud.api import tenants as tenants_module
from cloud.api.auth import AuthSettings, BrandingOut, configure_auth, hash_password, public_session
from cloud.models import Role, RoleAssignment, ScopeType, TenantBranding, User

if TYPE_CHECKING:  # Annotations only -- importing conftest at runtime would give
    # this module a second copy of it under a different name.
    from cloud.tests.conftest import SeededTenant, TwoTenants

#: See the note in ``test_auth.py``: the stored hash carries its own round
#: count, so a cheap one here exercises the same code at a runnable cost.
TEST_ROUNDS = 1_000

#: Exactly what a phone is allowed to learn about an integrator it has not
#: authenticated to. A field added to this set is a field anybody who guesses
#: a slug can read, so the set is written out rather than derived from the model.
PUBLIC_FIELDS = {
    "slug",
    "display_name",
    "logo_url",
    "primary_color",
    "secondary_color",
    "support_email",
    "support_phone",
    "support_url",
}

#: Not tenant data and not granted to ``veyviz_app`` at all -- reading it raises
#: a privilege error rather than returning nothing, so the catalogue walk below
#: treats it separately instead of pretending it is an empty table.
MIGRATION_LEDGER = "veyviz_schema_migrations"


# ------------------------------------------------------------------- fixtures
#
# Deliberately duplicated from ``test_auth.py`` rather than shared through
# ``conftest.py``: these two modules are the only users, and a fixture that
# configures signing keys is easier to trust when it is visible in the file that
# depends on it.


@pytest.fixture()
def signing_secret() -> bytes:
    """A fresh signing key per test. Generated, never written down."""
    return secrets.token_bytes(32)


@pytest.fixture()
def auth_settings(signing_secret: bytes) -> Iterator[AuthSettings]:
    previous = auth_module.current_auth_settings()
    settings = configure_auth(
        AuthSettings(
            secret=signing_secret, token_ttl_s=3600, pbkdf2_iterations=TEST_ROUNDS
        )
    )
    try:
        yield settings
    finally:
        configure_auth(previous)


@pytest.fixture()
def api(auth_settings: AuthSettings) -> FastAPI:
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
    """``make_person(tenant, email=..., password=..., role=...)`` -> user id."""

    def _make(
        tenant: "SeededTenant",
        *,
        email: str,
        password: Optional[str] = None,
        role: Optional[Role] = Role.TENANT_ADMIN,
        scope_type: ScopeType = ScopeType.TENANT,
        scope_id: Optional[uuid.UUID] = None,
        valid_until: Optional[datetime] = None,
    ) -> uuid.UUID:
        with db_module.platform_session() as session:
            user = User(
                tenant_id=tenant.tenant_id,
                email=email,
                display_name="Test Person",
                password_hash=(
                    hash_password(password, iterations=TEST_ROUNDS) if password else None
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
                        valid_until=valid_until,
                    )
                )
                session.flush()
            return user.id

    return _make


def _token(client: TestClient, slug: str, email: str, password: str) -> str:
    response = client.post(
        "/v1/auth/login", json={"slug": slug, "email": email, "password": password}
    )
    assert response.status_code == 200, response.text
    return str(response.json()["token"])


def _bearer(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ======================================================= the unauthenticated route


def test_branding_is_served_before_anyone_has_authenticated(
    client: TestClient, tenants: "TwoTenants"
) -> None:
    """``GET /v1/branding/{slug}`` with no header at all.

    This is what a phone opening ``veyviz://alpha`` calls. If it required a
    token, the login screen would have to be drawn in Veyviz's colours rather
    than the integrator's -- which for a white-labelled product is the whole
    proposition failing on the first screen a customer sees.
    """
    response = client.get("/v1/branding/alpha")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["slug"] == "alpha"
    assert body["display_name"] == tenants.alpha.name
    assert body["support_email"] == "support@alpha.example"
    assert body["primary_color"] == "#1f6feb"

    # Each integrator gets their own, and they are different.
    other = client.get("/v1/branding/beta").json()
    assert other["display_name"] == tenants.beta.name
    assert other != body

    # No credential was involved, and an Authorization header is not needed --
    # nor is a bad one fatal, since the route does not look at it.
    assert client.get("/v1/branding/alpha", headers=_bearer("nonsense")).status_code == 200


def test_the_public_response_carries_nothing_but_the_storefront(
    client: TestClient, tenants: "TwoTenants"
) -> None:
    """Enumerate the fields, because every one of them is world-readable.

    A logo, two colours and a support number are things an integrator prints on
    a van. A customer's name, a site address or a person's email would be a leak
    to anyone who can guess a slug, and a slug is guessable by design. Listing
    the permitted keys makes that a failing test rather than a code review nobody
    scheduled.
    """
    body = client.get("/v1/branding/alpha").json()
    assert set(body) == PUBLIC_FIELDS, (
        "the public branding response changed shape; every key in it is readable "
        f"without authentication. Unexpected: {sorted(set(body) - PUBLIC_FIELDS)}"
    )
    # The schema and the response agree, so a field added to the model shows up
    # here rather than only in whichever endpoint happened to be tested.
    assert set(BrandingOut.model_fields) == PUBLIC_FIELDS

    # Nothing about the customer, the site, the hub or any person is in there.
    rendered = client.get("/v1/branding/alpha").text
    for private in (
        str(tenants.alpha.tenant_id),
        str(tenants.alpha.account_id),
        str(tenants.alpha.site_id),
        str(tenants.alpha.hub_id),
        str(tenants.alpha.owner_user_id),
        "1 Example Road",
        "alpha-hub-0001",
        "owner@alpha.example",
    ):
        assert private not in rendered, f"{private!r} is in an unauthenticated response"


def test_the_public_branding_path_can_read_nothing_else(
    tenants: "TwoTenants",
    platform_engine: Engine,
    raw_app_sql: Callable[..., List[tuple]],
) -> None:
    """Measure the blast radius of the one route with no authentication.

    ``public_session`` is the exact posture that route runs on: ``veyviz_app``,
    no tenant context, no superuser anywhere. This walks PostgreSQL's own
    catalogue and reads *every* table in the schema through it. All of them are
    empty except ``tenant_branding``, and that is the database refusing rather
    than the endpoint being careful -- ``veyviz_current_tenant()`` is NULL, every
    ``tenant_isolation`` policy evaluates to NULL, and NULL is a denial.

    Reading the catalogue rather than a list means a table added by a later
    migration is covered here the day it lands. If somebody writes an ``events``
    table with a permissive read policy, this is where it surfaces.
    """
    with platform_engine.connect() as connection:
        tables = sorted(
            row[0]
            for row in connection.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            )
        )
        # Rows really exist in each of them, or "empty" below proves nothing.
        populated = {
            table: connection.execute(text(f'SELECT count(*) FROM "{table}"')).scalar_one()
            for table in tables
        }
    assert populated["accounts"] >= 2 and populated["users"] >= 2

    for table in tables:
        if table == MIGRATION_LEDGER:
            # Not tenant data. The app role holds no grant on it at all, which is
            # a stronger statement than "returns nothing" and worth asserting.
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                raw_app_sql(f'SELECT * FROM "{table}"')
            continue
        try:
            with public_session() as session:
                rows = session.execute(text(f'SELECT * FROM "{table}"')).fetchall()
        except ProgrammingError as exc:
            # A table the app role holds no SELECT grant on. Refused harder than
            # by a policy, so it passes for a better reason than emptiness.
            assert "permission denied" in str(exc).lower(), f"{table}: {exc}"
            continue
        if table == "tenant_branding":
            assert len(rows) == 2, "the storefront is the deliberate exception"
        else:
            assert rows == [], (
                f"{table} is readable with no tenant context; the unauthenticated "
                "branding route runs on exactly this connection"
            )


def test_an_unknown_slug_is_a_404(client: TestClient, tenants: "TwoTenants") -> None:
    """And says nothing about which integrators exist."""
    missing = client.get("/v1/branding/no-such-integrator")
    assert missing.status_code == 404
    assert "alpha" not in missing.text and "beta" not in missing.text


def test_a_slug_is_matched_without_regard_to_case_or_stray_space(
    client: TestClient, tenants: "TwoTenants"
) -> None:
    """A slug typed by a human, or auto-capitalised by a phone keyboard.

    Slugs are stored lower-case by a CHECK constraint. Matching case-sensitively
    would turn an iOS keyboard's helpfulness into "this integrator does not
    exist", which is a support call rather than a security property.
    """
    assert client.get("/v1/branding/ALPHA").json()["slug"] == "alpha"
    assert client.get("/v1/branding/Alpha").json()["slug"] == "alpha"


# ============================================================ the authenticated ones


def test_every_authenticated_role_can_see_its_own_branding(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
) -> None:
    """Including a Guest: they should know whose app they are holding.

    Somebody let into a house for a weekend needs the number to ring when the
    door does not open. That is the entire content of this table.
    """
    make_person(
        tenants.alpha,
        email="visitor@alpha.example",
        password="a-long-guest-password",
        role=Role.GUEST,
        scope_type=ScopeType.SITE,
        scope_id=tenants.alpha.site_id,
        valid_until=datetime.now(timezone.utc) + timedelta(days=1),
    )
    token = _token(client, "alpha", "visitor@alpha.example", "a-long-guest-password")
    mine = client.get("/v1/branding", headers=_bearer(token))
    assert mine.status_code == 200
    assert mine.json()["slug"] == "alpha"
    assert set(mine.json()) == PUBLIC_FIELDS

    # There is no way to ask this endpoint for somebody else's: it takes no
    # parameter of any kind. The tenant comes from the token.
    assert client.get("/v1/branding").status_code == 401


def test_the_login_response_and_the_public_route_agree(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
) -> None:
    """Branding is served at login as well, so a phone never draws twice."""
    make_person(
        tenants.alpha, email="admin@alpha.example", password="a-long-admin-password"
    )
    body = client.post(
        "/v1/auth/login",
        json={
            "slug": "alpha",
            "email": "admin@alpha.example",
            "password": "a-long-admin-password",
        },
    ).json()
    assert body["branding"] == client.get("/v1/branding/alpha").json()


# ==================================================================== writing


def test_only_a_tenant_admin_may_change_branding(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
) -> None:
    """An Owner runs their household; the storefront belongs to the integrator."""
    make_person(
        tenants.alpha,
        email="head@alpha.example",
        password="a-long-owner-password",
        role=Role.OWNER,
    )
    make_person(
        tenants.alpha,
        email="admin@alpha.example",
        password="a-long-admin-password",
        role=Role.TENANT_ADMIN,
    )
    owner_token = _token(client, "alpha", "head@alpha.example", "a-long-owner-password")
    admin_token = _token(client, "alpha", "admin@alpha.example", "a-long-admin-password")

    assert (
        client.patch(
            "/v1/branding", headers=_bearer(owner_token), json={"primary_color": "#ff0000"}
        ).status_code
        == 403
    )
    changed = client.patch(
        "/v1/branding", headers=_bearer(admin_token), json={"primary_color": "#ff0000"}
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["primary_color"] == "#ff0000"
    assert client.get("/v1/branding/alpha").json()["primary_color"] == "#ff0000"


def test_a_branding_change_reaches_one_integrator_only(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
    platform_engine: Engine,
) -> None:
    """Two storefronts in one table; an edit touches one row.

    The row is selected by the tenant in the caller's signed token -- not by an
    id in the request, of which there is none. Beta is checked through the
    superuser connection, which bypasses every policy, so "unchanged" means
    genuinely unchanged rather than merely invisible.
    """
    make_person(
        tenants.alpha, email="admin@alpha.example", password="a-long-admin-password"
    )
    token = _token(client, "alpha", "admin@alpha.example", "a-long-admin-password")

    with platform_engine.connect() as connection:
        before = connection.execute(
            text("SELECT display_name, primary_color, support_phone FROM tenant_branding "
                 "WHERE tenant_id = :t"),
            {"t": tenants.beta.tenant_id},
        ).one()

    assert (
        client.patch(
            "/v1/branding",
            headers=_bearer(token),
            json={
                "display_name": "Alpha Automation Pvt Ltd",
                "primary_color": "#00aa55",
                "support_phone": "+91-484-000-0000",
                "logo_url": "https://cdn.example/alpha.svg",
            },
        ).status_code
        == 200
    )

    with platform_engine.connect() as connection:
        after = connection.execute(
            text("SELECT display_name, primary_color, support_phone FROM tenant_branding "
                 "WHERE tenant_id = :t"),
            {"t": tenants.beta.tenant_id},
        ).one()
        mine = connection.execute(
            text("SELECT display_name FROM tenant_branding WHERE tenant_id = :t"),
            {"t": tenants.alpha.tenant_id},
        ).scalar_one()
    assert after == before
    assert mine == "Alpha Automation Pvt Ltd"
    assert client.get("/v1/branding/beta").json()["display_name"] == tenants.beta.name


def test_a_tenant_id_in_a_branding_body_is_refused(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
    platform_engine: Engine,
) -> None:
    """The obvious attack on a white-label endpoint, and it is a 422.

    If the row to edit were chosen by a body field, one integrator could repaint
    another's login screen -- change the support number and the customers ring
    the attacker. There is no such field, and sending one is refused rather than
    ignored so the attempt lands in a log.
    """
    make_person(
        tenants.alpha, email="admin@alpha.example", password="a-long-admin-password"
    )
    token = _token(client, "alpha", "admin@alpha.example", "a-long-admin-password")

    for body in (
        {"tenant_id": str(tenants.beta.tenant_id), "support_phone": "+91-999"},
        {"slug": "beta-hijack", "tenant": str(tenants.beta.tenant_id)},
    ):
        assert client.patch("/v1/branding", headers=_bearer(token), json=body).status_code == 422

    with platform_engine.connect() as connection:
        phone = connection.execute(
            text("SELECT support_phone FROM tenant_branding WHERE tenant_id = :t"),
            {"t": tenants.beta.tenant_id},
        ).scalar_one()
    assert phone == "+91-000-000-0000"


def test_an_unfiltered_branding_write_still_reaches_one_tenant(
    tenants: "TwoTenants",
    raw_app_sql: Callable[..., List[tuple]],
    platform_engine: Engine,
) -> None:
    """The endpoint deleted, the ``WHERE`` clause deleted, the guarantee intact.

    ``UPDATE tenant_branding SET slug = ...`` with no predicate whatsoever is
    what a handler looks like when somebody forgets the one line that matters.
    ``branding_write_is_tenant_scoped`` is why it takes one row instead of every
    row in the table -- readable by everyone does not mean writable by everyone.

    No ORM, no session, no router is in this path: it is a bare psycopg
    connection as ``veyviz_app`` running SQL this test wrote.
    """
    raw_app_sql(
        "UPDATE tenant_branding SET support_phone = '+91-111-111-1111'",
        tenant=tenants.alpha.tenant_id,
    )
    with platform_engine.connect() as connection:
        rows = dict(
            connection.execute(
                text("SELECT slug, support_phone FROM tenant_branding")
            ).all()
        )
    assert rows["alpha"] == "+91-111-111-1111"
    assert rows["beta"] == "+91-000-000-0000", "an unfiltered write crossed a tenant"


def test_a_slug_collision_is_a_409(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
) -> None:
    """Slugs are global because a slug is what an unauthenticated client presents.

    Two integrators cannot share one, so taking somebody else's is a refusal --
    and a readable one, not a 500 carrying a constraint name.
    """
    make_person(
        tenants.alpha, email="admin@alpha.example", password="a-long-admin-password"
    )
    token = _token(client, "alpha", "admin@alpha.example", "a-long-admin-password")

    taken = client.patch("/v1/branding", headers=_bearer(token), json={"slug": "beta"})
    assert taken.status_code == 409

    free = client.patch("/v1/branding", headers=_bearer(token), json={"slug": "alpha-uk"})
    assert free.status_code == 200
    assert client.get("/v1/branding/alpha-uk").json()["display_name"] == tenants.alpha.name
    assert client.get("/v1/branding/beta").json()["display_name"] == tenants.beta.name


def test_a_malformed_colour_or_slug_is_refused_at_both_layers(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
    raw_sql_as: Callable[..., psycopg.Connection],
) -> None:
    """A readable 422 from the endpoint, a CHECK constraint underneath it.

    The endpoint's validation exists so a console shows a useful message. The
    constraint exists because the endpoint is not the only way a row is ever
    written -- provisioning, a restore and somebody at a psql prompt all bypass
    it, and a colour column holding ``red; DROP`` is a rendering bug in an app
    nobody can hotfix.
    """
    make_person(
        tenants.alpha, email="admin@alpha.example", password="a-long-admin-password"
    )
    token = _token(client, "alpha", "admin@alpha.example", "a-long-admin-password")

    for body in (
        {"primary_color": "red"},
        {"primary_color": "#12345"},
        {"secondary_color": "#nothex"},
        {"slug": "Not A Slug"},
        {"slug": "-leading-dash"},
    ):
        assert client.patch("/v1/branding", headers=_bearer(token), json=body).status_code == 422, body

    connection = raw_sql_as("postgres")
    with pytest.raises(psycopg.errors.CheckViolation):
        with connection.transaction():
            connection.execute(
                "UPDATE tenant_branding SET primary_color = 'red' WHERE tenant_id = %s",
                (str(tenants.alpha.tenant_id),),
            )


def test_omitted_fields_are_left_alone_and_null_clears_an_optional_one(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
) -> None:
    """PATCH semantics, stated as behaviour rather than as an intention.

    A console saving a colour change must not wipe the support number it did not
    send. That is why absent and ``null`` mean different things here, and why
    this is a PATCH rather than a PUT.
    """
    make_person(
        tenants.alpha, email="admin@alpha.example", password="a-long-admin-password"
    )
    token = _token(client, "alpha", "admin@alpha.example", "a-long-admin-password")

    client.patch(
        "/v1/branding", headers=_bearer(token), json={"primary_color": "#123456"}
    )
    after = client.get("/v1/branding/alpha").json()
    assert after["primary_color"] == "#123456"
    assert after["support_phone"] == "+91-000-000-0000", "an untouched field was cleared"
    assert after["support_email"] == "support@alpha.example"

    cleared = client.patch(
        "/v1/branding", headers=_bearer(token), json={"support_phone": None}
    )
    assert cleared.status_code == 200
    assert cleared.json()["support_phone"] is None
    assert cleared.json()["support_email"] == "support@alpha.example"

    # A required column cannot be cleared: refused as a 422 rather than reaching
    # the database and coming back as a NOT NULL violation dressed as a 500.
    for required in ("slug", "display_name", "primary_color", "secondary_color"):
        response = client.patch(
            "/v1/branding", headers=_bearer(token), json={required: None}
        )
        assert response.status_code == 422, required


def test_a_branding_write_records_when_it_happened(
    client: TestClient,
    tenants: "TwoTenants",
    make_person: Callable[..., uuid.UUID],
    platform_engine: Engine,
) -> None:
    """``updated_at`` moves, because there is no trigger to move it.

    The column has a server default and nothing else; a row edited by a handler
    that forgot to touch it would claim to be as old as the tenant. Support
    asking "when did this logo change" deserves an answer.
    """
    make_person(
        tenants.alpha, email="admin@alpha.example", password="a-long-admin-password"
    )
    token = _token(client, "alpha", "admin@alpha.example", "a-long-admin-password")

    with platform_engine.connect() as connection:
        before = connection.execute(
            text("SELECT updated_at FROM tenant_branding WHERE tenant_id = :t"),
            {"t": tenants.alpha.tenant_id},
        ).scalar_one()

    assert (
        client.patch(
            "/v1/branding",
            headers=_bearer(token),
            json={"logo_url": "https://cdn.example/new.svg"},
        ).status_code
        == 200
    )

    with platform_engine.connect() as connection:
        after = connection.execute(
            text("SELECT updated_at FROM tenant_branding WHERE tenant_id = :t"),
            {"t": tenants.alpha.tenant_id},
        ).scalar_one()
    assert after > before


def test_the_branding_table_is_the_whole_of_the_public_surface() -> None:
    """One table, reviewable at a glance, rather than a column-level exception.

    The model is checked here as well as through the endpoint because the
    endpoint only serves what ``BrandingOut`` names -- a column added to the
    table but not to the schema would still be world-readable to anything that
    queries the table directly, which includes the next feature somebody writes.
    """
    columns = set(TenantBranding.__table__.columns.keys())
    assert columns == PUBLIC_FIELDS | {"tenant_id", "updated_at"}, (
        "tenant_branding is readable with no tenant context; every column in it "
        f"is public. Unexpected: {sorted(columns - PUBLIC_FIELDS)}"
    )
    # ``tenant_id`` and ``updated_at`` are in the table and deliberately not in
    # the response: an unauthenticated caller has no use for either.
    assert "tenant_id" not in BrandingOut.model_fields
    assert "updated_at" not in BrandingOut.model_fields


def test_the_public_route_holds_no_connection_open(tenants: "TwoTenants") -> None:
    """The unauthenticated path must not be a way to exhaust the pool.

    It is the one route anybody on the internet can call without a credential,
    so a session left open by it would be a denial of service that needs no
    account. ``public_session`` ends its transaction on every path out,
    including the raising one, which is what this checks.
    """
    engine = db_module.get_engine(db_module.DbRole.APP)
    for _ in range(20):
        with public_session() as session:
            session.execute(text("SELECT 1")).scalar_one()
    assert engine.pool.checkedout() == 0

    with pytest.raises(RuntimeError):
        with public_session() as session:
            session.execute(text("SELECT 1")).scalar_one()
            raise RuntimeError("something went wrong mid-request")
    assert engine.pool.checkedout() == 0
