"""SQLAlchemy models for the Veyviz cloud.

Import models from here rather than from the submodules, so that every model is
registered on :class:`~cloud.models.base.Base` before any mapper is configured --
a relationship that names a class no importer has loaded yet fails at the first
query rather than at import, which is a confusing place to find it.

The schema itself is created by ``cloud/migrations/*.sql``, never by
``Base.metadata.create_all()``. Row level security, forced RLS, policies with a
``TO`` clause and a non-superuser table owner have no SQLAlchemy expression, so
``create_all`` would silently produce a database that passes the ORM's idea of
the schema and none of the security properties this phase is about.
"""

from __future__ import annotations

from cloud.models.base import (
    NAMING_CONVENTION,
    TENANT_ID_COLUMN,
    ActivatableMixin,
    Base,
    TenantScopedMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
)
from cloud.models.tenancy import (
    PUBLIC_TABLES,
    TENANT_SCOPED_TABLES,
    Account,
    Device,
    Hub,
    Role,
    RoleAssignment,
    ScopeType,
    Site,
    Tenant,
    TenantBranding,
    User,
)

__all__ = [
    "Account",
    "ActivatableMixin",
    "Base",
    "Device",
    "Hub",
    "NAMING_CONVENTION",
    "PUBLIC_TABLES",
    "Role",
    "RoleAssignment",
    "ScopeType",
    "Site",
    "TENANT_ID_COLUMN",
    "TENANT_SCOPED_TABLES",
    "Tenant",
    "TenantBranding",
    "TenantScopedMixin",
    "TimestampMixin",
    "UUIDPrimaryKeyMixin",
    "User",
]
