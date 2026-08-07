"""The plumbing under the isolation guarantee.

``test_tenancy_isolation.py`` proves that PostgreSQL refuses a cross-tenant read.
That proof rests on two assumptions this file exists to check, because neither of
them is visible from a test that has already connected successfully:

1. **The application connects as ``veyviz_app``.** Every policy in
   ``001_tenancy.sql`` has a ``TO veyviz_app`` clause, and the superuser bypasses
   all of them. :func:`cloud.db.settings_from_env` derives the admin and platform
   URLs from the app URL by swapping the username -- so a bug in that swap, in
   either direction, is not a connection error. It is a service that runs
   perfectly and has no isolation at all. That is the failure mode that gets a
   product recalled, and it is four lines of ``urlsplit``.

2. **The tenant context ends when the transaction ends, on every path out.**
   Including the path where the request raised half way through, which is the
   one a hand-written reset would miss.

The RLS half of the story lives in ``test_tenancy_isolation.py`` and is
deliberately not repeated here: two tests that must be edited together are two
tests of which one will not be. This file covers what that file assumes.

Everything here talks to the real cluster except the URL arithmetic, which has no
database in it.
"""

from __future__ import annotations

import uuid
from urllib.parse import urlsplit

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from cloud import db as db_module
from cloud.db import (
    ADMIN_ROLE,
    APP_ROLE,
    DatabaseSettings,
    DbRole,
    TenantContextError,
    build_url,
)
from cloud.tests.conftest import DatabaseHandle, TwoTenants


# ------------------------------------------------------------------- URL shapes


def test_a_socket_directory_is_not_mistaken_for_a_hostname() -> None:
    """``host=/tmp`` is a directory, and libpq wants it as a query parameter.

    Getting this wrong produces a DNS failure that reads exactly like "the
    database is down", which is a bad half hour for whoever is on call.
    """
    url = build_url(database="veyviz", user=APP_ROLE, host="/tmp", port=5433)
    assert url == "postgresql+psycopg://veyviz_app@/veyviz?host=/tmp&port=5433"

    over_tcp = build_url(database="veyviz", user=APP_ROLE, host="db.internal", port=5432)
    assert over_tcp == "postgresql+psycopg://veyviz_app@db.internal:5432/veyviz"


def test_a_password_is_carried_but_never_invented() -> None:
    """Passwords come from the environment. There is none in source, in any tree."""
    assert "@" in build_url(user=APP_ROLE, password="s3cret")
    assert build_url(user=APP_ROLE, password="s3cret").startswith(
        "postgresql+psycopg://veyviz_app:s3cret@"
    )
    # And the default really is passwordless rather than defaulted to something.
    assert ":" not in urlsplit(build_url(user=APP_ROLE)).netloc


def test_the_derived_urls_change_the_user_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The admin and platform URLs must be the same cluster, same database.

    "Three roles, one database" is what makes the isolation story checkable: if
    the platform role could be pointed at a *different* database by a stray
    environment variable, provisioning would write tenants somewhere the
    application never reads, and every symptom would look like a caching bug.
    """
    monkeypatch.setenv(
        "VEYVIZ_DATABASE_URL", "postgresql+psycopg://veyviz_app@db.internal:6000/prod"
    )
    monkeypatch.delenv("VEYVIZ_ADMIN_DATABASE_URL", raising=False)
    monkeypatch.delenv("VEYVIZ_PLATFORM_DATABASE_URL", raising=False)

    settings = db_module.settings_from_env()
    for url in (settings.app_url, settings.admin_url, settings.platform_url):
        parts = urlsplit(url)
        assert parts.hostname == "db.internal"
        assert parts.port == 6000
        assert parts.path == "/prod"

    assert urlsplit(settings.app_url).username == APP_ROLE
    assert urlsplit(settings.admin_url).username == ADMIN_ROLE
    # The platform URL is the superuser, and it must NOT be the app role -- an
    # off-by-one in _swap_user that returned the app URL unchanged would leave
    # provisioning unable to work, which is noisy and fine. The dangerous
    # direction is the other one, checked immediately below.
    assert urlsplit(settings.platform_url).username != APP_ROLE


def test_the_application_url_is_never_silently_the_superuser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one derivation bug that would be invisible in production.

    If ``app_url`` ever came out carrying the platform user, every request would
    connect as a superuser, every RLS policy would be bypassed -- superusers are
    exempt from ``FORCE ROW LEVEL SECURITY`` -- and nothing would fail. Not a
    query, not a test that only checks its own tenant's rows, not a log line.
    The service would work, and it would serve every integrator's customers to
    every other integrator.
    """
    monkeypatch.setenv(
        "VEYVIZ_PLATFORM_DATABASE_URL", "postgresql+psycopg://postgres@/veyviz"
    )
    monkeypatch.delenv("VEYVIZ_DATABASE_URL", raising=False)
    monkeypatch.delenv("VEYVIZ_ADMIN_DATABASE_URL", raising=False)

    settings = db_module.settings_from_env()
    assert urlsplit(settings.app_url).username == APP_ROLE
    assert settings.url_for(DbRole.APP) != settings.url_for(DbRole.PLATFORM)
    assert settings.url_for(DbRole.ADMIN) != settings.url_for(DbRole.PLATFORM)


def test_default_platform_url_prefers_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deployment names its superuser URL; the local cluster is the fallback."""
    monkeypatch.setenv("VEYVIZ_PLATFORM_DATABASE_URL", "postgresql://someone@/elsewhere")
    assert db_module.default_platform_url() == "postgresql://someone@/elsewhere"

    monkeypatch.delenv("VEYVIZ_PLATFORM_DATABASE_URL", raising=False)
    assert urlsplit(db_module.default_platform_url()).username == (
        db_module.DEFAULT_PLATFORM_USER
    )


def test_url_for_covers_every_role() -> None:
    """A role with no branch would fall through to the superuser URL."""
    settings = DatabaseSettings(app_url="a", admin_url="b", platform_url="c")
    seen = {role: settings.url_for(role) for role in DbRole}
    assert seen == {DbRole.APP: "a", DbRole.ADMIN: "b", DbRole.PLATFORM: "c"}


def test_an_engine_for_an_unconfigured_role_refuses_to_be_built() -> None:
    """Better a loud error at startup than a connection to whatever is default."""
    previous = db_module.current_settings()
    try:
        db_module.configure(previous, admin_url="")
        with pytest.raises(db_module.DatabaseNotConfigured):
            db_module.get_engine(DbRole.ADMIN)
    finally:
        db_module.configure(previous)
        db_module.dispose()


# -------------------------------------------------------------- tenant context


def test_tenant_connection_scopes_raw_sql_the_same_way_as_a_session(
    tenants: TwoTenants,
) -> None:
    """The Core path and the ORM path must isolate identically.

    ``tenant_connection`` exists for reporting queries and bulk ingest, where an
    ORM session buys nothing. If it were the weaker of the two, every future
    "just a quick report query" would be the leak.
    """
    alpha, beta = tenants.alpha, tenants.beta
    with db_module.tenant_connection(alpha.tenant_id) as connection:
        assert db_module.current_tenant(connection) == alpha.tenant_id
        rows = connection.execute(text("SELECT id FROM accounts")).all()
        assert rows, "alpha should be able to see its own account"
        assert all(row[0] != beta.account_id for row in rows)

    with db_module.tenant_connection(beta.tenant_id) as connection:
        ids = {row[0] for row in connection.execute(text("SELECT id FROM accounts"))}
    assert alpha.account_id not in ids


def test_a_failed_tenant_session_rolls_back_and_still_clears_the_tenant(
    tenants: TwoTenants, app_engine: Engine
) -> None:
    """The unhappy path is the one that leaks a pooled connection's context.

    A session that raised on its way out is exactly the case a hand-written
    ``RESET`` would miss. Here the rollback ends the transaction, which is what
    reverts the setting, and the pool's checkin scrub is the second belt.
    """
    boom = RuntimeError("something failed half way through the request")
    with pytest.raises(RuntimeError):
        with db_module.tenant_session(tenants.alpha.tenant_id) as session:
            session.execute(text("SELECT 1"))
            raise boom

    # Pool is small; the connection that just misbehaved is almost certainly the
    # one handed back here. It must carry no tenant.
    with app_engine.connect() as connection:
        assert db_module.current_tenant(connection) is None


def test_platform_session_rolls_back_on_failure(
    test_database: DatabaseHandle, platform_engine: Engine
) -> None:
    """Provisioning is not exempt from atomicity.

    A half-created tenant -- a ``tenants`` row with no ``tenant_branding`` -- is a
    tenant nobody can log in to, because the login screen resolves branding by
    slug before it has any tenant context at all.
    """
    name = f"rolled-back-{uuid.uuid4().hex[:8]}"
    with pytest.raises(RuntimeError):
        with db_module.platform_session() as session:
            db_module.provision_tenant(session, name=name, slug=name)
            raise RuntimeError("the provisioning step after this one failed")

    with platform_engine.connect() as connection:
        found = connection.execute(
            text("SELECT count(*) FROM tenants WHERE name = :name"), {"name": name}
        ).scalar_one()
    assert found == 0


def test_provisioning_gives_every_tenant_a_branding_row(
    platform_engine: Engine,
) -> None:
    """Because the slug is resolved before anyone has logged in.

    A tenant provisioned without branding is one whose customers reach a login
    screen that cannot decide whose logo to draw, and the fix is a migration
    somebody writes at the worst possible moment.
    """
    slug = f"integrator-{uuid.uuid4().hex[:8]}"
    with db_module.platform_session() as session:
        tenant_id = db_module.provision_tenant(
            session,
            name="Some Integrator",
            slug=slug,
            support_email="help@example.test",
        )

    with platform_engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT slug, display_name, support_email FROM tenant_branding "
                "WHERE tenant_id = :id"
            ),
            {"id": tenant_id},
        ).one()
    assert row.slug == slug
    assert row.display_name == "Some Integrator"
    assert row.support_email == "help@example.test"
