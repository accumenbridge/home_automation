"""Schema migrations for the Veyviz cloud.

The SQL files in this package are the source of truth for the database schema.
The SQLAlchemy models in :mod:`cloud.models` are a typed view *of* that schema,
not a generator of it, and ``cloud/tests/test_tenancy_isolation.py`` fails if the
two drift apart.

That direction is deliberate. The properties this phase exists to guarantee --
``FORCE ROW LEVEL SECURITY``, policies carrying a ``TO`` clause, tables owned by
a non-superuser role that is itself subject to those policies -- have no
expression in SQLAlchemy's DDL layer. Generating the schema from models and then
bolting the security on afterwards would mean the interesting half lives in a
file nobody reads next to the one they do.

Adding a table later
--------------------
Write ``00N_your_thing.sql``, and if the table is tenant-scoped give it a
``tenant_id uuid NOT NULL REFERENCES tenants(id)`` column and one line::

    SET ROLE veyviz_owner;
    CREATE TABLE ...;
    SELECT veyviz_enable_tenant_rls('your_table');
    RESET ROLE;

``veyviz_enable_tenant_rls`` enables *and forces* RLS, installs the standard
policy and issues the runtime grants. Forgetting it is not a silent mistake:
``test_every_tenant_scoped_table_is_protected`` walks the live catalogue and
fails on any table that has a ``tenant_id`` column without forced RLS and a
policy.
"""

from __future__ import annotations

from cloud.migrations.runner import (
    MIGRATIONS_DIR,
    VERSION_TABLE,
    Migration,
    MigrationError,
    apply_migrations,
    applied_versions,
    create_database,
    discover,
    drop_database,
    main,
    to_libpq,
    with_database,
)

__all__ = [
    "MIGRATIONS_DIR",
    "VERSION_TABLE",
    "Migration",
    "MigrationError",
    "apply_migrations",
    "applied_versions",
    "create_database",
    "discover",
    "drop_database",
    "main",
    "to_libpq",
    "with_database",
]
