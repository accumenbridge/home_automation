"""Declarative base and the mixins every Veyviz cloud table is built from.

These classes describe the schema that ``cloud/migrations/*.sql`` creates; they
do not create it. ``Base.metadata.create_all()`` is never called, and calling it
would produce tables with no row level security on them -- which is precisely the
shape of database this phase exists to prevent. The drift between the two is
tested rather than trusted: ``test_orm_metadata_matches_the_migrated_schema``
compares this metadata against the live catalogue column by column.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Final

from sqlalchemy import Boolean, DateTime, ForeignKey, MetaData, text
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

__all__ = [
    "ActivatableMixin",
    "Base",
    "NAMING_CONVENTION",
    "TENANT_ID_COLUMN",
    "TenantScopedMixin",
    "TimestampMixin",
    "UUIDPrimaryKeyMixin",
]

#: The column name every RLS policy keys on. Named once so a future table cannot
#: quietly call it something else and fall outside ``veyviz_enable_tenant_rls``.
TENANT_ID_COLUMN: Final[str] = "tenant_id"

#: Deterministic constraint names, so a migration and the ORM agree on what a
#: constraint is called and an integrity error names something a human can find.
NAMING_CONVENTION: Final[dict[str, str]] = {
    "ix": "%(table_name)s_%(column_0_N_name)s_idx",
    "uq": "%(table_name)s_%(column_0_N_name)s_key",
    "ck": "%(table_name)s_%(constraint_name)s",
    "fk": "%(table_name)s_%(column_0_N_name)s_fkey",
    "pk": "%(table_name)s_pkey",
}


class Base(DeclarativeBase):
    """Declarative base for every cloud model."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class UUIDPrimaryKeyMixin:
    """A ``uuid`` primary key defaulted by the database.

    UUIDs rather than sequences because ids cross a tenant boundary in logs,
    support tickets and URLs, and a sequential id tells an integrator how many
    customers their competitor on the same cluster has.
    """

    id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )


class TimestampMixin:
    """``created_at`` / ``updated_at``, defaulted server-side.

    Server-side because rows are also written by migrations and by the
    provisioning path, and a timestamp that only exists when the ORM wrote the
    row is a timestamp you cannot sort by.
    """

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class TenantScopedMixin:
    """The column PostgreSQL's policies compare against ``veyviz.tenant_id``.

    Presence of this mixin is not what protects a table -- the policy created by
    ``veyviz_enable_tenant_rls`` is. The mixin exists so the two are spelled the
    same way, and so that a reader can tell at a glance which tables are inside
    the isolation boundary.
    """

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )


class ActivatableMixin:
    """A soft on/off switch. Deactivating is not deleting.

    A hub that has been decommissioned still owns a year of events and a backup
    somebody may have to restore; deleting the row would take those with it.
    """

    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
