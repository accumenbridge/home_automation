"""Isolation, proved at the layer that enforces it.

HOW TO READ THESE TESTS
-----------------------
Every assertion about isolation in this file is made through :func:`raw_app_sql`
-- a bare psycopg connection as ``veyviz_app``, running SQL the test wrote
verbatim. No model, no session, no repository, no query builder is in the path.
That is the whole discipline: if a test reached the database through the
application's own data-access layer, then a ``WHERE tenant_id = ...`` added by
that layer would make it pass, and the test would be evidence about the
application rather than about the database. Delete every ``WHERE`` clause in
``cloud/api`` and these tests are unaffected, because there are none in them to
delete -- several of them deliberately use ``SELECT * FROM <table>`` with no
predicate at all.

Every test that asserts "zero rows" also asserts, through the superuser
connection, that the rows it could not see genuinely exist. Otherwise "zero" is
indistinguishable from an empty database and the suite would pass against a
schema with no data and no policies.
"""

from __future__ import annotations

import threading
import uuid
from datetime import timedelta
from typing import TYPE_CHECKING, Callable, List, Tuple

import psycopg
import pytest
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from cloud import db as db_module
from cloud.db import (
    ADMIN_ROLE,
    APP_ROLE,
    DEFAULT_PLATFORM_USER as PLATFORM_ROLE,
    DbRole,
    TenantContextError,
)
from cloud.migrations import apply_migrations, create_database, drop_database, with_database
from cloud.models import Account, Base, Role, ScopeType, TenantBranding

if TYPE_CHECKING:  # Annotations only -- importing conftest at runtime would give
    # this module a second copy of it under a different name.
    from cloud.tests.conftest import TwoTenants

#: Owns the tables. Named here because two tests connect as it on purpose.
OWNER_ROLE = "veyviz_owner"

#: Every tenant-scoped table, queried without any predicate whatsoever.
UNFILTERED_READS: Tuple[str, ...] = (
    "SELECT * FROM tenants",
    "SELECT * FROM accounts",
    "SELECT * FROM sites",
    "SELECT * FROM hubs",
    "SELECT * FROM devices",
    "SELECT * FROM users",
    "SELECT * FROM role_assignments",
)


def _count(rows: List[tuple]) -> int:
    return int(rows[0][0])


# =========================================================== the named tests


def test_cross_tenant_access_denied(
    tenants: "TwoTenants",
    raw_app_sql: Callable[..., List[tuple]],
    platform_engine: Engine,
) -> None:
    """Tenant A, holding tenant B's primary keys, reads nothing.

    This is the acceptance test from the phase contract. The connection is
    ``veyviz_app``; the tenant context is A's; the queries name B's rows by id,
    which is the strongest form of the attempt -- there is no guessing involved,
    the attacker already knows exactly what to ask for.
    """
    alpha, beta = tenants.alpha, tenants.beta

    # First: the rows are really there. Without this, every assertion below
    # would also pass against an empty database.
    with platform_engine.connect() as connection:
        assert connection.execute(
            text("SELECT count(*) FROM accounts WHERE tenant_id = :t"),
            {"t": beta.tenant_id},
        ).scalar_one() == 1
        assert connection.execute(
            text("SELECT count(*) FROM devices WHERE tenant_id = :t"),
            {"t": beta.tenant_id},
        ).scalar_one() == 1

    targeted = [
        ("SELECT * FROM tenants WHERE id = %s", beta.tenant_id),
        ("SELECT * FROM accounts WHERE id = %s", beta.account_id),
        ("SELECT * FROM sites WHERE id = %s", beta.site_id),
        ("SELECT * FROM hubs WHERE id = %s", beta.hub_id),
        ("SELECT * FROM devices WHERE id = %s", beta.device_id),
        ("SELECT * FROM users WHERE id = %s", beta.owner_user_id),
    ]
    for sql, key in targeted:
        rows = raw_app_sql(sql, (key,), tenant=alpha.tenant_id)
        assert rows == [], f"tenant A saw a row of tenant B's via {sql!r}"

    # A join is not a way around it either: a policy that only filtered the
    # outermost relation would let this through.
    joined = raw_app_sql(
        "SELECT d.id FROM devices d "
        "JOIN hubs h ON h.id = d.hub_id "
        "JOIN sites s ON s.id = h.site_id "
        "JOIN accounts a ON a.id = s.account_id "
        "WHERE a.tenant_id = %s",
        (beta.tenant_id,),
        tenant=alpha.tenant_id,
    )
    assert joined == []

    # And an aggregate, which no application-side row filter could have touched.
    assert _count(
        raw_app_sql(
            "SELECT count(*) FROM accounts WHERE tenant_id = %s",
            (beta.tenant_id,),
            tenant=alpha.tenant_id,
        )
    ) == 0

    # The same connection, same query shape, tenant A's own row: visible. The
    # database is refusing a tenant boundary, not refusing everything.
    assert (
        raw_app_sql(
            "SELECT id FROM accounts WHERE id = %s",
            (alpha.account_id,),
            tenant=alpha.tenant_id,
        )
        != []
    )


def test_rls_survives_missing_application_filter(
    tenants: "TwoTenants",
    raw_app_sql: Callable[..., List[tuple]],
    platform_engine: Engine,
) -> None:
    """The application's own filtering, deliberately deleted.

    Every statement here is a bare ``SELECT * FROM <table>`` -- exactly what an
    endpoint that forgot its ``.filter(Model.tenant_id == ...)`` would emit. Two
    integrators are in the database. Each read returns one tenant's rows.
    """
    alpha, beta = tenants.alpha, tenants.beta

    with platform_engine.connect() as connection:
        # Two of everything exists, seen from a connection that bypasses RLS.
        for table in ("tenants", "accounts", "sites", "hubs", "devices", "users"):
            total = connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()
            assert total == 2, f"expected two tenants' worth of {table}, got {total}"

    for sql in UNFILTERED_READS:
        rows_a = raw_app_sql(sql, tenant=alpha.tenant_id)
        rows_b = raw_app_sql(sql, tenant=beta.tenant_id)
        assert len(rows_a) == 1, f"{sql!r} leaked {len(rows_a)} rows to tenant A"
        assert len(rows_b) == 1, f"{sql!r} leaked {len(rows_b)} rows to tenant B"
        # Not merely "one row each" -- different rows each. A policy that always
        # returned the first row would satisfy the count and nothing else.
        assert rows_a != rows_b

    # An unfiltered aggregate over the whole table still sees one tenant.
    assert _count(raw_app_sql("SELECT count(*) FROM devices", tenant=alpha.tenant_id)) == 1

    # A subquery is not a side door: the inner SELECT is filtered too, so the
    # classic "SELECT ... WHERE x IN (SELECT ... FROM other_tenant)" returns
    # nothing rather than everything.
    assert (
        raw_app_sql(
            "SELECT * FROM hubs WHERE site_id IN (SELECT id FROM sites)",
            tenant=alpha.tenant_id,
        )
        != []
    )
    assert _count(
        raw_app_sql(
            "SELECT count(*) FROM hubs WHERE site_id = %s",
            (beta.site_id,),
            tenant=alpha.tenant_id,
        )
    ) == 0


def test_expired_guest_is_denied_by_the_database(
    tenants: "TwoTenants",
    make_guest: Callable[..., uuid.UUID],
    raw_app_sql: Callable[..., List[tuple]],
    platform_engine: Engine,
) -> None:
    """A closed window and a foreign tenant are refused by the same mechanism.

    Three grants, one query shape, one connection, one tenant context. The only
    difference between them is time and tenant, and the policy treats both the
    same way: the row is not returned, so nothing downstream can authorise
    against it. There is no sweeper in this system and nothing to schedule --
    the denial happens in whichever transaction asks first after ``valid_until``
    passes.
    """
    alpha, beta = tenants.alpha, tenants.beta

    still_open = make_guest(alpha, opens_in=timedelta(hours=-1), closes_in=timedelta(hours=1))
    expired = make_guest(alpha, opens_in=timedelta(hours=-2), closes_in=timedelta(minutes=-1))
    not_yet = make_guest(alpha, opens_in=timedelta(hours=1), closes_in=timedelta(hours=2))
    revoked = make_guest(alpha, revoked=True)
    stranger = make_guest(beta, opens_in=timedelta(hours=-1), closes_in=timedelta(hours=1))

    # All five rows exist. The expired one has not been deleted by anything.
    with platform_engine.connect() as connection:
        stored = connection.execute(
            text("SELECT count(*) FROM role_assignments WHERE role = 'guest'")
        ).scalar_one()
        assert stored == 5

    lookup = "SELECT id FROM role_assignments WHERE id = %s"

    assert raw_app_sql(lookup, (still_open,), tenant=alpha.tenant_id) != [], (
        "a guest inside their window should be visible; if this fails the rest "
        "of the test proves nothing"
    )
    assert raw_app_sql(lookup, (expired,), tenant=alpha.tenant_id) == []
    assert raw_app_sql(lookup, (not_yet,), tenant=alpha.tenant_id) == []
    assert raw_app_sql(lookup, (revoked,), tenant=alpha.tenant_id) == []
    # The stranger: same query, same denial, different reason. That equivalence
    # is the requirement -- an expired guest is denied exactly as a person from
    # another integrator is.
    assert raw_app_sql(lookup, (stranger,), tenant=alpha.tenant_id) == []

    # And with no predicate at all -- an endpoint that forgot both the tenant
    # filter and the date filter -- only the live grants come back: alpha's
    # seeded owner plus the one open guest.
    everything = raw_app_sql("SELECT id, role FROM role_assignments", tenant=alpha.tenant_id)
    assert sorted(str(row[1]) for row in everything) == ["guest", "owner"]


# ================================================= the mechanism, not the app


def test_the_application_role_cannot_bypass_row_level_security(
    raw_app_sql: Callable[..., List[tuple]]
) -> None:
    """``veyviz_app`` is not a superuser and does not hold BYPASSRLS.

    Both attributes silently switch every policy in the schema off. Asserting
    them here means the isolation tests below cannot be passing for the trivial
    reason that they are running as a role the policies do not apply to.
    """
    rows = raw_app_sql(
        "SELECT rolname, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = ANY(%s)",
        ([APP_ROLE, ADMIN_ROLE, OWNER_ROLE],),
    )
    assert len(rows) == 3
    for name, is_super, bypasses in rows:
        assert not is_super, f"{name} is a superuser"
        assert not bypasses, f"{name} may bypass RLS"


def test_force_rls_applies_even_to_the_table_owner(
    tenants: "TwoTenants", raw_app_sql: Callable[..., List[tuple]]
) -> None:
    """The role that owns the tables reads through the policies too.

    ``ENABLE ROW LEVEL SECURITY`` exempts the table owner. An application that
    owns its own schema and only ENABLEs RLS therefore has policies that do
    nothing at all, and every isolation test it writes passes for the wrong
    reason. ``FORCE ROW LEVEL SECURITY`` removes the exemption; this test is what
    tells us the word is actually there.
    """
    alpha, beta = tenants.alpha, tenants.beta

    as_owner = raw_app_sql(
        "SELECT tenant_id FROM accounts", tenant=alpha.tenant_id, role=OWNER_ROLE
    )
    assert [row[0] for row in as_owner] == [alpha.tenant_id]

    assert (
        raw_app_sql(
            "SELECT * FROM accounts WHERE id = %s",
            (beta.account_id,),
            tenant=alpha.tenant_id,
            role=OWNER_ROLE,
        )
        == []
    )


def test_no_tenant_context_means_no_rows(
    tenants: "TwoTenants", raw_app_sql: Callable[..., List[tuple]]
) -> None:
    """An unset context is a denial, not a wildcard.

    The failure mode of a bug in the context-setting code is a blank screen. It
    is never somebody else's house. That direction is chosen by the policy
    expression: ``tenant_id = NULL`` is NULL, and NULL is not true.
    """
    for sql in UNFILTERED_READS:
        assert raw_app_sql(sql) == [], f"{sql!r} returned rows with no tenant context"

    # A context set to a tenant that does not exist behaves the same way.
    assert raw_app_sql("SELECT * FROM accounts", tenant=uuid.uuid4()) == []


def test_every_tenant_scoped_table_is_protected(
    raw_app_sql: Callable[..., List[tuple]]
) -> None:
    """Walk PostgreSQL's catalogue: any table with ``tenant_id`` is locked down.

    This test reads the live database rather than a list in Python, so it also
    covers tables added by migrations written after this file. A later agent who
    creates ``events`` with a ``tenant_id`` and forgets
    ``veyviz_enable_tenant_rls`` fails here, in the suite everyone runs, rather
    than in production.
    """
    rows = raw_app_sql(
        """
        SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity,
               (SELECT count(*) FROM pg_policy p WHERE p.polrelid = c.oid)
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind = 'r'
          AND n.nspname = 'public'
          AND EXISTS (
              SELECT 1 FROM pg_attribute a
              WHERE a.attrelid = c.oid
                AND a.attname = 'tenant_id'
                AND a.attnum > 0
                AND NOT a.attisdropped
          )
        ORDER BY c.relname
        """
    )
    assert rows, "no tenant-scoped tables found -- the schema did not migrate"
    for name, enabled, forced, policy_count in rows:
        assert enabled, f"{name} has a tenant_id but row level security is off"
        assert forced, f"{name} has RLS enabled but not FORCED; its owner is exempt"
        assert policy_count >= 1, f"{name} has forced RLS and no policy: it denies everyone"

    # ``tenants`` is keyed on its own primary key rather than a tenant_id column,
    # so it is checked separately rather than being quietly missed by the walk.
    tenants_row = raw_app_sql(
        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
        "WHERE oid = 'public.tenants'::regclass"
    )
    assert tenants_row == [(True, True)]


def test_every_policy_actually_restricts_by_tenant(
    raw_app_sql: Callable[..., List[tuple]]
) -> None:
    """A policy that exists is not the same as a policy that isolates.

    The coverage walk above proves every tenant-scoped table *has* a policy. It
    would pass just as happily on ``USING (true)``, which is a policy that
    permits everything -- so on its own it checks that somebody remembered to
    type the word POLICY, not that the data is separated. That is the shape of
    green test that retires an auditor's attention while protecting nothing.

    This one reads each policy's actual expression and requires it to reference
    the tenant setting. A policy that forgot its tenant predicate, or that was
    loosened to ``true`` during a debugging session and never put back, fails
    here.
    """
    rows = raw_app_sql(
        """
        SELECT c.relname, p.polname,
               pg_get_expr(p.polqual, p.polrelid),
               pg_get_expr(p.polwithcheck, p.polrelid)
        FROM pg_policy p
        JOIN pg_class c ON c.oid = p.polrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
        ORDER BY c.relname, p.polname
        """
    )
    assert rows, "no policies at all -- the schema did not migrate"

    # The one deliberate exception, stated by name so adding a second public
    # table is a decision somebody makes here rather than a default they inherit.
    # Branding is served unauthenticated at the login screen: an integrator's
    # name and logo are on their own app's splash and are not a secret.
    public_by_design = {("tenant_branding", "branding_is_public")}

    offenders = []
    for table, policy, qual, with_check in rows:
        if (table, policy) in public_by_design:
            continue
        expressions = " ".join(e for e in (qual, with_check) if e)
        # Either spelling counts: the raw GUC, or veyviz_current_tenant(), which
        # reads that same GUC and returns NULL when it is unset -- and a NULL
        # comparison denies, so an unset context is a closed door rather than an
        # open one. Naming the function here rather than only the GUC keeps this
        # test honest about what the schema actually does; requiring the literal
        # string would have failed a codebase that was doing the right thing in a
        # better way, which is how a test teaches people to work around it.
        if not any(
            marker in expressions
            for marker in ("veyviz.tenant_id", "veyviz_current_tenant")
        ):
            offenders.append(
                f"{table}.{policy} does not isolate by tenant: "
                f"{expressions or 'no expression'}"
            )

    assert not offenders, (
        "policies that exist but do not isolate by tenant:\n  " + "\n  ".join(offenders)
    )


def test_tenant_context_does_not_leak_across_pooled_connections(
    tenants: "TwoTenants",
) -> None:
    """A connection handed back to the pool carries no tenant into the next user.

    This is the leak that kills a multi-tenant service in production and never in
    a test: request A sets a session-level tenant, the connection goes back to
    the pool still holding it, and request B -- which forgot to set its own --
    silently serves A's data. Pinning the pool to a single physical connection
    makes the reuse certain rather than probable, so the assertion is about the
    same backend process both times.
    """
    original = db_module.current_settings()
    db_module.configure(original, pool_size=1, max_overflow=0)
    try:
        engine = db_module.get_engine(DbRole.APP)

        with db_module.tenant_session(tenants.alpha.tenant_id) as session:
            first_pid = session.execute(text("SELECT pg_backend_pid()")).scalar_one()
            assert session.execute(
                text("SELECT current_setting('veyviz.tenant_id', true)")
            ).scalar_one() == str(tenants.alpha.tenant_id)
            assert session.query(Account).count() == 1

        # Same physical connection, no context set by us at all.
        with engine.connect() as connection:
            second_pid = connection.execute(text("SELECT pg_backend_pid()")).scalar_one()
            assert second_pid == first_pid, (
                "the pool handed out a different backend; this test needs the "
                "same one to say anything about leakage"
            )
            leftover = connection.execute(
                text("SELECT nullif(current_setting('veyviz.tenant_id', true), '')")
            ).scalar_one()
            assert leftover is None, f"the connection came back carrying {leftover!r}"
            assert connection.execute(text("SELECT count(*) FROM accounts")).scalar_one() == 0
    finally:
        db_module.configure(original)


def test_a_session_level_tenant_setting_is_scrubbed_at_checkin(
    tenants: "TwoTenants",
) -> None:
    """The second belt, tested on its own rather than assumed.

    The previous test would pass on ``SET LOCAL`` semantics alone, because a
    transaction-local setting dies with its transaction whatever the pool does.
    So this one sets the tenant the *wrong* way -- session-level, and committed,
    exactly what a well-meaning "set it once at checkout" refactor would produce
    -- and then checks that the connection still comes back clean. That is the
    ``RESET ALL`` on checkin doing the work, and if it is ever removed this test
    is what notices.
    """
    original = db_module.current_settings()
    db_module.configure(original, pool_size=1, max_overflow=0)
    try:
        engine = db_module.get_engine(DbRole.APP)
        with engine.connect() as connection:
            first_pid = connection.execute(text("SELECT pg_backend_pid()")).scalar_one()
            connection.execute(
                text("SELECT set_config('veyviz.tenant_id', :tenant, false)"),
                {"tenant": str(tenants.alpha.tenant_id)},
            )
            # Committed on purpose: without this the rollback at checkin would
            # undo the setting and the test would prove nothing about the scrub.
            connection.commit()
            assert connection.execute(
                text("SELECT current_setting('veyviz.tenant_id', true)")
            ).scalar_one() == str(tenants.alpha.tenant_id)

        with engine.connect() as connection:
            assert (
                connection.execute(text("SELECT pg_backend_pid()")).scalar_one()
                == first_pid
            )
            assert (
                connection.execute(
                    text("SELECT nullif(current_setting('veyviz.tenant_id', true), '')")
                ).scalar_one()
                is None
            )
            assert connection.execute(text("SELECT count(*) FROM accounts")).scalar_one() == 0
    finally:
        db_module.configure(original)


def test_set_tenant_outside_a_transaction_is_refused() -> None:
    """A transaction-local setting with no transaction is a silent no-op.

    PostgreSQL accepts ``set_config(..., true)`` outside a transaction block and
    applies it to nothing, which would leave a caller believing it had a tenant
    context while every query returned zero rows -- or worse, in some future
    refactor, while the value was set session-wide. Refusing loudly is the only
    honest option.
    """
    engine = db_module.get_engine(DbRole.APP)
    with engine.connect() as connection:
        assert not connection.in_transaction()
        with pytest.raises(TenantContextError):
            db_module.set_tenant(connection, uuid.uuid4())


def test_tenant_session_requires_a_real_tenant_id() -> None:
    """There is no "no tenant" session and no default tenant.

    A caller that does not know which tenant it is serving must not reach the
    database at all; giving it a session that happens to see nothing would turn a
    programming error into an empty page nobody investigates.
    """
    with pytest.raises(TenantContextError):
        with db_module.tenant_session(None):  # type: ignore[arg-type]
            pass
    with pytest.raises(TenantContextError):
        with db_module.tenant_session("not-a-uuid"):
            pass


def test_the_tenant_context_is_restored_after_an_inner_commit(
    tenants: "TwoTenants",
) -> None:
    """Committing mid-session does not silently drop the tenant.

    ``SET LOCAL`` ends with its transaction, so a session that commits and keeps
    working would continue with no context -- reading nothing and, on write,
    failing a WITH CHECK for reasons that look nothing like the cause. The
    ``after_begin`` hook re-applies the setting to each new transaction.
    """
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        assert session.query(Account).count() == 1
        session.commit()
        assert session.execute(
            text("SELECT current_setting('veyviz.tenant_id', true)")
        ).scalar_one() == str(tenants.alpha.tenant_id)
        assert session.query(Account).count() == 1


# ================================================================= the writes


def test_a_write_cannot_name_another_tenant(
    tenants: "TwoTenants", raw_sql_as: Callable[..., psycopg.Connection]
) -> None:
    """``WITH CHECK`` refuses an insert stamped with somebody else's tenant.

    Reading is the leak everyone thinks of; writing is the one that corrupts two
    integrators at once. The policy carries a WITH CHECK clause for exactly this.
    """
    connection = raw_sql_as(APP_ROLE)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with connection.transaction():
            connection.execute(
                "SELECT set_config('veyviz.tenant_id', %s, true)",
                (str(tenants.alpha.tenant_id),),
            )
            connection.execute(
                "INSERT INTO accounts (tenant_id, name) VALUES (%s, %s)",
                (str(tenants.beta.tenant_id), "planted"),
            )


def test_an_update_cannot_move_a_row_to_another_tenant(
    tenants: "TwoTenants", raw_sql_as: Callable[..., psycopg.Connection]
) -> None:
    """Nor can an existing row be walked across the boundary."""
    connection = raw_sql_as(APP_ROLE)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with connection.transaction():
            connection.execute(
                "SELECT set_config('veyviz.tenant_id', %s, true)",
                (str(tenants.alpha.tenant_id),),
            )
            connection.execute(
                "UPDATE accounts SET tenant_id = %s WHERE id = %s",
                (str(tenants.beta.tenant_id), str(tenants.alpha.account_id)),
            )


def test_an_unfiltered_delete_cannot_reach_another_tenant(
    tenants: "TwoTenants",
    raw_app_sql: Callable[..., List[tuple]],
    platform_engine: Engine,
) -> None:
    """``DELETE FROM devices`` -- no predicate -- takes only one tenant's rows.

    The read case is the one people test. This is the one that turns a forgotten
    filter into an incident report, and the policy covers it identically.
    """
    raw_app_sql("DELETE FROM devices", tenant=tenants.alpha.tenant_id)
    with platform_engine.connect() as connection:
        survivors = connection.execute(
            text("SELECT tenant_id FROM devices")
        ).scalars().all()
    assert survivors == [tenants.beta.tenant_id]


def test_a_child_cannot_point_at_another_tenants_parent(
    tenants: "TwoTenants", raw_sql_as: Callable[..., psycopg.Connection]
) -> None:
    """Composite foreign keys make a mixed-tenant hierarchy unrepresentable.

    Attempted from the *superuser* connection, which bypasses every policy: this
    is a structural constraint rather than a security policy, and it holds for
    the paths that RLS deliberately does not cover -- provisioning, restores,
    migrations, somebody at a psql prompt.
    """
    connection = raw_sql_as(PLATFORM_ROLE)
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        with connection.transaction():
            connection.execute(
                "INSERT INTO sites (tenant_id, account_id, name) "
                "VALUES (%s, %s, 'smuggled')",
                (str(tenants.alpha.tenant_id), str(tenants.beta.account_id)),
            )


# ================================================= roles, guests and branding


def test_a_guest_without_a_closing_time_is_rejected(
    tenants: "TwoTenants", raw_sql_as: Callable[..., psycopg.Connection]
) -> None:
    """The database refuses to store an unbounded guest pass.

    "Time-limited" is a property of the row, not a convention the code is
    supposed to follow. A CHECK constraint means no endpoint, script or manual
    fix-up can produce a guest who never expires -- and the attempt here is made
    as the *superuser*, on the provisioning path, which is precisely where such a
    row would otherwise be born and where no policy would have stopped it.
    """
    connection = raw_sql_as(PLATFORM_ROLE)
    user_id = uuid.uuid4()
    with connection.transaction():
        connection.execute(
            "INSERT INTO users (id, tenant_id, email, display_name) "
            "VALUES (%s, %s, 'forever@alpha.example', 'Forever')",
            (str(user_id), str(tenants.alpha.tenant_id)),
        )

    with pytest.raises(psycopg.errors.CheckViolation):
        with connection.transaction():
            connection.execute(
                "INSERT INTO role_assignments (tenant_id, user_id, role) "
                "VALUES (%s, %s, 'guest')",
                (str(tenants.alpha.tenant_id), str(user_id)),
            )

    # The same row with a closing time is accepted, so the constraint is about
    # the missing expiry and not about guests in general.
    with connection.transaction():
        connection.execute(
            "INSERT INTO role_assignments (tenant_id, user_id, role, valid_until) "
            "VALUES (%s, %s, 'guest', now() + interval '2 hours')",
            (str(tenants.alpha.tenant_id), str(user_id)),
        )


def test_an_expired_guest_cannot_be_resurrected_by_an_update(
    tenants: "TwoTenants",
    make_guest: Callable[..., uuid.UUID],
    raw_app_sql: Callable[..., List[tuple]],
    platform_engine: Engine,
) -> None:
    """Pushing ``valid_until`` forward on a closed pass does nothing.

    The UPDATE policy's USING clause carries the same window predicate as the
    SELECT policy, so an expired row is invisible to UPDATE as well: the
    statement affects zero rows rather than reopening the door. Re-admitting a
    guest means issuing a new pass, which leaves a row an audit can find.
    """
    expired = make_guest(
        tenants.alpha, opens_in=timedelta(hours=-2), closes_in=timedelta(minutes=-1)
    )
    raw_app_sql(
        "UPDATE role_assignments SET valid_until = now() + interval '1 day' WHERE id = %s",
        (expired,),
        tenant=tenants.alpha.tenant_id,
    )
    with platform_engine.connect() as connection:
        still_closed = connection.execute(
            text("SELECT valid_until < now() FROM role_assignments WHERE id = :id"),
            {"id": expired},
        ).scalar_one()
    assert still_closed is True
    assert raw_app_sql(
        "SELECT id FROM role_assignments WHERE id = %s", (expired,), tenant=tenants.alpha.tenant_id
    ) == []


def test_the_admin_role_sees_expired_grants_but_only_its_own_tenant(
    tenants: "TwoTenants",
    make_guest: Callable[..., uuid.UUID],
    raw_app_sql: Callable[..., List[tuple]],
) -> None:
    """History for the console, isolation for everybody.

    A tenant admin has to be able to answer "who had access to this house last
    month", and the ordinary app role must not. Splitting that by *database
    role* rather than by a session flag matters: a flag is something a bug can
    set, a role is decided by the connection string before any of our code runs.
    """
    expired_alpha = make_guest(
        tenants.alpha, opens_in=timedelta(hours=-2), closes_in=timedelta(minutes=-1)
    )
    expired_beta = make_guest(
        tenants.beta, opens_in=timedelta(hours=-2), closes_in=timedelta(minutes=-1)
    )

    lookup = "SELECT id FROM role_assignments WHERE id = %s"
    assert raw_app_sql(lookup, (expired_alpha,), tenant=tenants.alpha.tenant_id) == []
    assert (
        raw_app_sql(
            lookup, (expired_alpha,), tenant=tenants.alpha.tenant_id, role=ADMIN_ROLE
        )
        != []
    )
    # Same console, other integrator's expired grant: still nothing.
    assert (
        raw_app_sql(
            lookup, (expired_beta,), tenant=tenants.alpha.tenant_id, role=ADMIN_ROLE
        )
        == []
    )


def test_branding_is_readable_without_a_tenant_context(
    tenants: "TwoTenants", raw_app_sql: Callable[..., List[tuple]]
) -> None:
    """The login screen resolves a slug before anybody has authenticated.

    This is the single deliberate hole in the read isolation, and it is a whole
    table rather than a column-level exception so that it is reviewable at a
    glance. What is exposed is a logo, two colours and a support number -- the
    things an integrator prints on a van.
    """
    rows = raw_app_sql("SELECT slug FROM tenant_branding ORDER BY slug")
    assert [row[0] for row in rows] == ["alpha", "beta"]

    # Nothing else is readable from that same context-free connection.
    assert raw_app_sql("SELECT * FROM tenants") == []
    assert raw_app_sql("SELECT * FROM accounts") == []


def test_branding_writes_are_still_tenant_scoped(
    tenants: "TwoTenants", raw_sql_as: Callable[..., psycopg.Connection]
) -> None:
    """Readable by everyone does not mean writable by everyone."""
    connection = raw_sql_as(APP_ROLE)
    with connection.transaction():
        connection.execute(
            "SELECT set_config('veyviz.tenant_id', %s, true)",
            (str(tenants.alpha.tenant_id),),
        )
        cursor = connection.execute(
            "UPDATE tenant_branding SET support_phone = '+91-111' WHERE tenant_id = %s",
            (str(tenants.beta.tenant_id),),
        )
        assert cursor.rowcount == 0


def test_branding_carries_nothing_but_public_facing_fields() -> None:
    """A guard on the one table that is readable without a tenant context.

    If a later change adds a customer name, a site address or an email belonging
    to a person here, it becomes world-readable to anyone who can guess a slug.
    Enumerating the permitted columns makes that a failing test rather than a
    code review nobody scheduled.
    """
    allowed = {
        "tenant_id",
        "slug",
        "display_name",
        "logo_url",
        "primary_color",
        "secondary_color",
        "support_email",
        "support_phone",
        "support_url",
        "updated_at",
    }
    actual = set(TenantBranding.__table__.columns.keys())
    assert actual == allowed, (
        "tenant_branding is readable with no tenant context; every column in it "
        "is public. Unexpected columns: "
        f"{sorted(actual - allowed)}"
    )


# ============================================================ schema and harness


def test_orm_metadata_matches_the_migrated_schema(platform_engine: Engine) -> None:
    """The models describe the schema the migrations actually built.

    The SQL files are the source of truth and the ORM is a view of them, which
    only works if the two are kept honest. This walks the live catalogue and
    compares it column by column, so a migration that adds a column without
    touching the model -- or a model that grows one the database has never heard
    of -- fails here instead of at the first query in production.
    """
    inspector = inspect(platform_engine)
    live_tables = set(inspector.get_table_names(schema="public"))

    for table in Base.metadata.sorted_tables:
        assert table.name in live_tables, f"{table.name} is modelled but not migrated"
        live_columns = {column["name"] for column in inspector.get_columns(table.name)}
        modelled = set(table.columns.keys())
        assert modelled == live_columns, (
            f"{table.name} drifted: only in the model {sorted(modelled - live_columns)}, "
            f"only in the database {sorted(live_columns - modelled)}"
        )


def test_the_role_enum_in_python_matches_the_one_in_postgresql(
    raw_app_sql: Callable[..., List[tuple]]
) -> None:
    """Every role the contract names exists on both sides of the wire."""
    contract = {
        "owner",
        "family",
        "guest",
        "caretaker",
        "installer",
        "technician",
        "tenant_admin",
    }
    assert {member.value for member in Role} == contract

    stored = {
        row[0]
        for row in raw_app_sql(
            "SELECT e.enumlabel FROM pg_enum e "
            "JOIN pg_type t ON t.oid = e.enumtypid WHERE t.typname = 'veyviz_role'"
        )
    }
    assert stored == contract

    scopes = {
        row[0]
        for row in raw_app_sql(
            "SELECT e.enumlabel FROM pg_enum e "
            "JOIN pg_type t ON t.oid = e.enumtypid WHERE t.typname = 'veyviz_scope'"
        )
    }
    assert scopes == {member.value for member in ScopeType}


def test_the_migration_ledger_records_what_it_applied(platform_engine: Engine) -> None:
    """Migrations ran, in order, and said so."""
    with platform_engine.connect() as connection:
        versions = (
            connection.execute(
                text("SELECT version FROM veyviz_schema_migrations ORDER BY version")
            )
            .scalars()
            .all()
        )
    assert versions[:2] == ["000", "001"]


@pytest.mark.slow
def test_two_concurrent_bootstraps_do_not_collide(cluster_url: str) -> None:
    """Two pytest sessions starting at the same instant both get a database.

    The interesting collision is not the database name -- those are random -- but
    the roles, which are cluster-wide and created by ``000_roles.sql``. Two
    processes bootstrapping different databases race on ``pg_authid``, and the
    loser must carry on rather than fail the run. This is the property that keeps
    a parallel CI job from flaking for reasons that have nothing to do with the
    code under review.
    """
    failures: List[BaseException] = []
    built: List[str] = []
    barrier = threading.Barrier(2)

    def bootstrap() -> None:
        name = f"veyviz_race_{uuid.uuid4().hex[:10]}"
        try:
            barrier.wait(timeout=10)
            create_database(cluster_url, name)
            apply_migrations(with_database(cluster_url, name))
            built.append(name)
        except BaseException as exc:  # noqa: BLE001 - reported, not swallowed
            failures.append(exc)
        finally:
            drop_database(cluster_url, name)

    threads = [threading.Thread(target=bootstrap) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert not failures, f"concurrent bootstrap failed: {failures!r}"
    assert len(built) == 2


def test_the_fixtures_hand_out_two_genuinely_separate_tenants(
    tenants: "TwoTenants",
) -> None:
    """A sanity check on the harness itself.

    Every "zero rows" assertion in this file is only meaningful because two
    populated tenants exist. If the seeding fixture ever quietly produced one
    tenant, or the same tenant twice, the whole suite would go green while
    proving nothing -- so the fixture's own premise is asserted rather than
    assumed.
    """
    assert tenants.alpha.tenant_id != tenants.beta.tenant_id
    assert tenants.alpha.account_id != tenants.beta.account_id
    assert tenants.alpha.hub_id != tenants.beta.hub_id
    assert tenants.alpha.owner_user_id != tenants.beta.owner_user_id


def test_a_tenant_session_reaches_the_orm_without_any_filter(
    tenants: "TwoTenants",
) -> None:
    """The shape application code is meant to use, end to end.

    ``session.query(Account).all()`` with no predicate at all. This is what an
    endpoint looks like when the isolation is where it belongs: there is no
    tenant filter to forget, because there is no tenant filter.
    """
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        names = [account.name for account in session.query(Account).all()]
    assert names == [f"{tenants.alpha.name} Customer"]

    with db_module.tenant_session(tenants.beta.tenant_id) as session:
        names = [account.name for account in session.query(Account).all()]
    assert names == [f"{tenants.beta.name} Customer"]


def test_the_fastapi_dependency_binds_and_then_releases_the_tenant(
    tenants: "TwoTenants",
) -> None:
    """``open_tenant_session`` is a generator dependency, and it lets go.

    This is the shape every router in ``cloud/api`` will use, so its two halves
    both matter: inside the request the session is bound to the caller's tenant,
    and once the generator is exhausted -- which is what FastAPI does at the end
    of a request, on the error path as well as the happy one -- the transaction
    is over and the binding with it.
    """
    generator = db_module.open_tenant_session(tenants.alpha.tenant_id)
    session = next(generator)
    assert db_module.current_tenant(session.connection()) == tenants.alpha.tenant_id
    assert session.query(Account).count() == 1
    with pytest.raises(StopIteration):
        next(generator)
    assert not session.is_active or not session.in_transaction()


def test_the_admin_engine_is_tenant_scoped_through_the_orm_too(
    tenants: "TwoTenants",
) -> None:
    """The console's connection is a different login, not a different rulebook.

    Worth its own test because "admin" is exactly the word under which a bypass
    usually gets added. ``veyviz_admin_app`` sees more *time* than the app role
    and not one row more *tenant*.
    """
    with db_module.tenant_session(tenants.alpha.tenant_id, role=DbRole.ADMIN) as session:
        assert session.execute(text("SELECT current_user")).scalar_one() == ADMIN_ROLE
        assert session.query(Account).count() == 1
        assert (
            session.execute(
                text("SELECT count(*) FROM accounts WHERE tenant_id = :t"),
                {"t": tenants.beta.tenant_id},
            ).scalar_one()
            == 0
        )


def test_an_applied_migration_cannot_be_edited_underneath_a_database(
    cluster_url: str,
) -> None:
    """Changing a migration that already ran is an error, not a silent no-op.

    Without the checksum, editing an applied file changes what a *fresh* database
    gets and leaves every existing one behind -- and the two then differ in ways
    nobody notices until a query fails in one environment only. This is the
    property that keeps ``001_tenancy.sql`` from being quietly amended once the
    policies are live somewhere.
    """
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from cloud.migrations import MigrationError

    name = f"veyviz_edit_{uuid.uuid4().hex[:10]}"
    create_database(cluster_url, name)
    url = with_database(cluster_url, name)
    try:
        with TemporaryDirectory() as directory:
            migration = Path(directory) / "900_scratch.sql"
            migration.write_text("SELECT 1;\n", encoding="utf-8")
            assert apply_migrations(url, directory=Path(directory)) == ["900"]
            assert apply_migrations(url, directory=Path(directory)) == []

            migration.write_text("SELECT 2;\n", encoding="utf-8")
            with pytest.raises(MigrationError, match="has changed since it was applied"):
                apply_migrations(url, directory=Path(directory))
    finally:
        drop_database(cluster_url, name)
