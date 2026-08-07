"""Fixtures for the cloud suite. Every one of them talks to a real PostgreSQL.

There is no SQLite fallback and no in-memory double, deliberately. The property
this phase exists to prove -- that a cross-tenant read is refused by the database
rather than by the application -- has no meaning against an engine that has no
row level security. A suite that ran green on SQLite would be a suite that proved
nothing while looking like it proved everything, which is worse than no suite.

WHAT GETS BUILT, AND WHEN
-------------------------
Once per pytest session: a brand-new database on the running cluster, named
``veyviz_test_<pid>_<random>``, migrated with the real ``cloud/migrations``
files, and dropped at the end with ``WITH (FORCE)`` so a leaked connection cannot
leave it behind. The name carries the pid and eight random hex digits, so two
sessions started in the same second on the same machine build two databases and
neither can see or drop the other's. That is what "robust when run twice
concurrently" means here: not a lock, but no shared name to contend for.

Between tests: every table is truncated by a superuser connection. Truncation
walks ``pg_tables`` rather than a hard-coded list, so tables added by later
migrations are cleaned too and nobody has to remember to update this file.

THE THREE WAYS TO REACH THE DATABASE, AND WHICH TO USE
------------------------------------------------------
``platform_db``      superuser, no tenant scoping. **Seeding and provisioning
                     only.** It bypasses RLS; a test that uses it to make an
                     assertion about isolation is asserting nothing.
``tenant_db``        an ORM session as ``veyviz_app``, bound to one tenant. What
                     application code uses.
``raw_sql_as``       a bare psycopg connection as a named role, with no ORM, no
                     model and no query builder anywhere in the path. This is the
                     one the isolation tests use, because a test that goes
                     through the application's own query layer can be made to
                     pass by the application's own filtering, and then it is
                     testing the wrong layer.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, ContextManager, Iterator, List, Optional

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session

from cloud import db as db_module
from cloud.db import ADMIN_ROLE, APP_ROLE, DbRole
from cloud.migrations import (
    apply_migrations,
    create_database,
    drop_database,
    to_libpq,
    with_database,
)
from cloud.models import Account, Device, Hub, Role, RoleAssignment, ScopeType, Site, User

#: Role the migrations and the seeding fixtures connect as.
PLATFORM_ROLE = os.environ.get("VEYVIZ_PG_SUPERUSER", "postgres")

#: Never truncated between tests: it is the migration ledger, not data.
_NEVER_TRUNCATE = frozenset({"veyviz_schema_migrations"})


# --------------------------------------------------------------- the database


@dataclass(frozen=True)
class DatabaseHandle:
    """The throwaway database this session built, and how to reach it."""

    name: str
    platform_url: str
    app_url: str
    admin_url: str

    @property
    def platform_dsn(self) -> str:
        """libpq form, for ``psycopg.connect`` without SQLAlchemy."""
        return to_libpq(self.platform_url)

    @property
    def app_dsn(self) -> str:
        return to_libpq(self.app_url)

    @property
    def admin_dsn(self) -> str:
        return to_libpq(self.admin_url)

    def dsn_for(self, role: str) -> str:
        """libpq DSN for an arbitrary role on this database.

        Used by the isolation tests to connect as ``veyviz_owner`` and prove that
        ``FORCE ROW LEVEL SECURITY`` binds even the role that owns the tables.
        """
        return db_module.build_url(
            database=self.name, user=role, driver="postgresql"
        )


@pytest.fixture(scope="session")
def cluster_url() -> str:
    """Superuser URL for the *cluster*, pointed at the ``postgres`` database.

    ``CREATE DATABASE`` cannot run inside the database being created, so the
    bootstrap needs somewhere else to stand.
    """
    return db_module.build_url(user=PLATFORM_ROLE, database="postgres")


@pytest.fixture(scope="session")
def test_database(cluster_url: str) -> Iterator[DatabaseHandle]:
    """A real, migrated, private PostgreSQL database for this pytest session."""
    name = f"veyviz_test_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    created = create_database(cluster_url, name)
    assert created, f"{name} already existed, which should be impossible"

    platform_url = with_database(cluster_url, name)
    apply_migrations(platform_url)

    handle = DatabaseHandle(
        name=name,
        platform_url=platform_url,
        app_url=db_module.build_url(database=name, user=APP_ROLE),
        admin_url=db_module.build_url(database=name, user=ADMIN_ROLE),
    )
    try:
        yield handle
    finally:
        # Dispose first: an engine holding a pooled connection would otherwise
        # make the drop wait, and WITH (FORCE) would kill our own connection out
        # from under a later fixture's teardown.
        db_module.dispose()
        drop_database(cluster_url, name)


@pytest.fixture(scope="session", autouse=True)
def configured_database(test_database: DatabaseHandle) -> Iterator[db_module.DatabaseSettings]:
    """Point :mod:`cloud.db` at the throwaway database, for the whole session.

    Autouse and session-scoped so that *any* module under test -- an API router,
    an alert dispatcher, a backup job -- reaches this database through the
    ordinary ``cloud.db`` entry points without having to be told about the test
    harness. Small pools, because a test session has no concurrency to speak of
    and a small pool makes connection reuse (and therefore any context leak)
    happen sooner rather than later.
    """
    settings = db_module.configure(
        db_module.DatabaseSettings(
            app_url=test_database.app_url,
            admin_url=test_database.admin_url,
            platform_url=test_database.platform_url,
            pool_size=2,
            max_overflow=2,
        )
    )
    try:
        yield settings
    finally:
        db_module.dispose()


# ----------------------------------------------------------------- engines


@pytest.fixture(scope="session")
def app_engine(configured_database: db_module.DatabaseSettings) -> Engine:
    """Engine connected as ``veyviz_app``. RLS applies to everything it does."""
    return db_module.get_engine(DbRole.APP)


@pytest.fixture(scope="session")
def admin_engine(configured_database: db_module.DatabaseSettings) -> Engine:
    """Engine connected as ``veyviz_admin_app`` (the integrator's own console)."""
    return db_module.get_engine(DbRole.ADMIN)


@pytest.fixture(scope="session")
def platform_engine(configured_database: db_module.DatabaseSettings) -> Engine:
    """Superuser engine. Seeding and provisioning only -- it bypasses RLS."""
    return db_module.get_engine(DbRole.PLATFORM)


# --------------------------------------------------------------- clean slate


@pytest.fixture(autouse=True)
def clean_database(platform_engine: Engine) -> Iterator[None]:
    """Empty every table before each test.

    The table list comes from the live catalogue, so a table introduced by a
    migration written after this file was is still cleaned. ``CASCADE`` because
    the hierarchy is a chain of foreign keys and truncating it in dependency
    order by hand is a list that would rot.
    """
    with platform_engine.begin() as connection:
        names = [
            row[0]
            for row in connection.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            )
            if row[0] not in _NEVER_TRUNCATE
        ]
        if names:
            targets = ", ".join(f'"{name}"' for name in names)
            connection.execute(text(f"TRUNCATE TABLE {targets} RESTART IDENTITY CASCADE"))
    yield


# ---------------------------------------------------------------- sessions


@pytest.fixture()
def platform_db() -> Iterator[Session]:
    """Superuser ORM session. **Seeding and provisioning only.**

    This session bypasses every policy in the schema, which is exactly why no
    isolation assertion may be made through it.
    """
    with db_module.platform_session() as session:
        yield session


@pytest.fixture()
def tenant_db() -> Callable[..., ContextManager[Session]]:
    """``tenant_db(tenant_id)`` -> a context manager giving an app-role session.

    Usage::

        with tenant_db(tenants.alpha.tenant_id) as session:
            assert session.query(Account).count() == 1

    Pass ``role=DbRole.ADMIN`` for the tenant-admin console's connection, which
    is scoped to the same tenant but may read role assignments whose window has
    closed.
    """

    def _open(
        tenant_id: uuid.UUID, *, role: DbRole = DbRole.APP
    ) -> ContextManager[Session]:
        return db_module.tenant_session(tenant_id, role=role)

    return _open


@pytest.fixture()
def tenant_conn() -> Callable[..., ContextManager[Connection]]:
    """``tenant_conn(tenant_id)`` -> a Core connection inside a bound transaction."""

    def _open(
        tenant_id: uuid.UUID, *, role: DbRole = DbRole.APP
    ) -> ContextManager[Connection]:
        return db_module.tenant_connection(tenant_id, role=role)

    return _open


# --------------------------------------------------------------- raw psycopg


#: The role that owns every table. NOLOGIN on purpose -- see _connect below.
OWNER_ROLE = "veyviz_owner"


@pytest.fixture()
def raw_sql_as(test_database: DatabaseHandle) -> Iterator[Callable[..., psycopg.Connection]]:
    """``raw_sql_as("veyviz_app")`` -> a bare psycopg connection to the test DB.

    No SQLAlchemy, no model, no session, no query builder. This is the fixture
    the isolation tests use, and using it is the point: a test written through
    the application's own data-access layer can be made to pass by that layer's
    filtering, so it cannot tell you whether the *database* would have refused.
    Everything opened here is closed at the end of the test.
    """
    opened: List[psycopg.Connection] = []

    def _connect(role: str = APP_ROLE, *, autocommit: bool = False) -> psycopg.Connection:
        if role == OWNER_ROLE:
            # veyviz_owner is NOLOGIN by design: a session authenticated as the
            # role that owns every table could ALTER TABLE ... NO FORCE ROW
            # LEVEL SECURITY or DROP POLICY and take the isolation model apart
            # from the inside, needing no privilege it was not already granted.
            # Reaching it the way migrations do -- SET ROLE from a superuser
            # connection -- tests the same property (FORCE RLS binds the owner)
            # without the schema having to keep a login it should not have.
            connection = psycopg.connect(test_database.platform_dsn)
            connection.autocommit = autocommit
            connection.execute(f'SET ROLE "{OWNER_ROLE}"')
            opened.append(connection)
            return connection
        connection = psycopg.connect(test_database.dsn_for(role))
        connection.autocommit = autocommit
        opened.append(connection)
        return connection

    try:
        yield _connect
    finally:
        for connection in opened:
            try:
                connection.close()
            except Exception:  # pragma: no cover - teardown must not mask a failure
                pass


@pytest.fixture()
def raw_app_sql(
    raw_sql_as: Callable[..., psycopg.Connection]
) -> Callable[..., List[tuple]]:
    """``raw_app_sql(sql, params, tenant=...)`` -> rows, as ``veyviz_app``.

    Opens a fresh connection, begins a transaction, sets the tenant GUC
    transaction-locally when one is given, and runs the statement verbatim. The
    SQL is whatever the caller wrote: no filter is added, and there is no
    application layer in the path that could add one.
    """

    def _run(
        sql: str,
        params: Optional[tuple] = None,
        *,
        tenant: Optional[uuid.UUID] = None,
        role: str = APP_ROLE,
    ) -> List[tuple]:
        connection = raw_sql_as(role)
        with connection.transaction():
            if tenant is not None:
                connection.execute(
                    "SELECT set_config('veyviz.tenant_id', %s, true)", (str(tenant),)
                )
            cursor = connection.execute(sql, params)  # type: ignore[arg-type]
            return list(cursor.fetchall()) if cursor.description else []

    return _run


# ------------------------------------------------------------------ seeding


@dataclass(frozen=True)
class SeededTenant:
    """One fully populated integrator: customer, site, hub, device, owner."""

    tenant_id: uuid.UUID
    slug: str
    name: str
    account_id: uuid.UUID
    site_id: uuid.UUID
    hub_id: uuid.UUID
    device_id: uuid.UUID
    owner_user_id: uuid.UUID


@dataclass(frozen=True)
class TwoTenants:
    """Two integrators on one cluster. The shape every isolation test needs."""

    alpha: SeededTenant
    beta: SeededTenant


@pytest.fixture()
def seed_tenant(platform_engine: Engine) -> Callable[..., SeededTenant]:
    """``seed_tenant("acme")`` -> a whole hierarchy, created as the superuser.

    Seeding goes through the platform role on purpose. Creating an integrator is
    the one operation that precedes the existence of a tenant context, so there
    is no tenant to set; and using the app role to seed would mean the fixture
    itself depended on the thing under test.
    """

    def _seed(slug: str, *, name: Optional[str] = None) -> SeededTenant:
        display = name or slug.replace("-", " ").title()
        with db_module.platform_session() as session:
            tenant_id = db_module.provision_tenant(
                session,
                name=display,
                slug=slug,
                support_email=f"support@{slug}.example",
                support_phone="+91-000-000-0000",
            )
            account = Account(tenant_id=tenant_id, name=f"{display} Customer")
            session.add(account)
            session.flush()

            site = Site(
                tenant_id=tenant_id,
                account_id=account.id,
                name=f"{display} House",
                address="1 Example Road",
            )
            session.add(site)
            session.flush()

            hub = Hub(
                tenant_id=tenant_id,
                site_id=site.id,
                name=f"{display} Hub",
                serial=f"{slug}-hub-0001",
                heartbeat_interval_s=300,
            )
            session.add(hub)
            session.flush()

            device = Device(
                tenant_id=tenant_id,
                hub_id=hub.id,
                node_id="utility-01",
                kind="utility",
                name="Utility Node",
            )
            session.add(device)

            owner = User(
                tenant_id=tenant_id,
                email=f"owner@{slug}.example",
                display_name=f"{display} Owner",
            )
            session.add(owner)
            session.flush()

            session.add(
                RoleAssignment(
                    tenant_id=tenant_id,
                    user_id=owner.id,
                    role=Role.OWNER,
                    scope_type=ScopeType.TENANT,
                )
            )
            session.flush()

            return SeededTenant(
                tenant_id=tenant_id,
                slug=slug,
                name=display,
                account_id=account.id,
                site_id=site.id,
                hub_id=hub.id,
                device_id=device.id,
                owner_user_id=owner.id,
            )

    return _seed


@pytest.fixture()
def tenants(seed_tenant: Callable[..., SeededTenant]) -> TwoTenants:
    """Two seeded integrators, ``alpha`` and ``beta``.

    Two rather than one because isolation is a claim about a *pair*: with a
    single tenant in the database, "returns no rows" is indistinguishable from
    "the database is empty", and every isolation test would pass on an empty
    schema.
    """
    return TwoTenants(alpha=seed_tenant("alpha"), beta=seed_tenant("beta"))


@pytest.fixture()
def make_guest(platform_engine: Engine) -> Callable[..., uuid.UUID]:
    """``make_guest(tenant, opens_in=..., closes_in=...)`` -> assignment id.

    Windows are expressed relative to now, in real time, because the guest
    expiry this suite is about happens against ``now()`` inside a PostgreSQL
    policy. There is no virtual clock on this side of the wire: ``sim/`` and
    ``hub/`` are banned from reading wall time so their four-week scenarios stay
    testable, but a cloud that could not read the clock could not expire a pass.
    """

    def _make(
        tenant: SeededTenant,
        *,
        email: Optional[str] = None,
        opens_in: timedelta = timedelta(hours=-1),
        closes_in: timedelta = timedelta(hours=1),
        revoked: bool = False,
    ) -> uuid.UUID:
        now = datetime.now(timezone.utc)
        with db_module.platform_session() as session:
            guest = User(
                tenant_id=tenant.tenant_id,
                email=email or f"guest-{uuid.uuid4().hex[:8]}@{tenant.slug}.example",
                display_name="Weekend Guest",
            )
            session.add(guest)
            session.flush()
            assignment = RoleAssignment(
                tenant_id=tenant.tenant_id,
                user_id=guest.id,
                role=Role.GUEST,
                scope_type=ScopeType.SITE,
                scope_id=tenant.site_id,
                valid_from=now + opens_in,
                valid_until=now + closes_in,
                revoked_at=now if revoked else None,
                note="seeded by the test suite",
            )
            session.add(assignment)
            session.flush()
            return assignment.id

    return _make
