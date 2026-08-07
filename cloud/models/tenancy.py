"""Tenant -> Account -> Site -> Hub -> Device, the people, and their grants.

A typed view of the schema in ``cloud/migrations/001_tenancy.sql``. Read that
file for the row level security; read this one for the shape.

Two structural decisions are worth knowing before using these classes.

**Every level carries ``tenant_id``, including the ones that could infer it.**
A device's tenant is derivable from its hub, its hub's site and that site's
account -- and deriving it is exactly what a policy must not have to do, because
a policy that joins is a policy that can be defeated by a row the join cannot
see. Denormalising the tenant onto every row is what lets the isolation predicate
be a single indexed equality on the table being read.

**The redundancy is then made safe by composite foreign keys.** ``sites`` points
at ``accounts (id, tenant_id)``, not at ``accounts (id)``. So a site cannot name
an account belonging to another integrator: PostgreSQL rejects the row. The
denormalised column cannot drift from the hierarchy it duplicates, which is the
usual objection to denormalising it.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Final, List, Optional

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ENUM as PgEnum
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from cloud.models.base import (
    ActivatableMixin,
    Base,
    TenantScopedMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
)

__all__ = [
    "Account",
    "Device",
    "Hub",
    "PUBLIC_TABLES",
    "Role",
    "RoleAssignment",
    "ScopeType",
    "Site",
    "TENANT_SCOPED_TABLES",
    "Tenant",
    "TenantBranding",
    "User",
]


class Role(str, enum.Enum):
    """Who someone is, inside one tenant.

    ``GUEST`` is the only role the database itself constrains in time: a guest
    row without a ``valid_until`` violates a CHECK constraint, and a guest row
    whose window has closed is filtered out by the ``role_assignments_effective``
    policy. Both are in ``001_tenancy.sql``; neither is enforced here, because
    an enum in Python is a label and a constraint in PostgreSQL is a guarantee.
    """

    OWNER = "owner"
    FAMILY = "family"
    GUEST = "guest"
    CARETAKER = "caretaker"
    INSTALLER = "installer"
    TECHNICIAN = "technician"
    TENANT_ADMIN = "tenant_admin"


class ScopeType(str, enum.Enum):
    """How wide a grant reaches. ``TENANT`` is the only one with no scope id."""

    TENANT = "tenant"
    ACCOUNT = "account"
    SITE = "site"
    HUB = "hub"


def _pg_enum(python_enum: type[enum.Enum], name: str) -> PgEnum:
    """Map a Python enum onto an existing PostgreSQL enum type.

    ``create_type=False`` because the type is created by the migration. If this
    module were allowed to create it, the type would exist in a development
    database and not in production, which is the kind of difference that is only
    discovered by a deploy.
    """
    return PgEnum(
        python_enum,
        name=name,
        create_type=False,
        values_callable=lambda members: [member.value for member in members],
    )


class Tenant(UUIDPrimaryKeyMixin, TimestampMixin, ActivatableMixin, Base):
    """An integrator. The root of everything, and the isolation boundary."""

    __tablename__ = "tenants"

    name: Mapped[str] = mapped_column(Text, nullable=False)

    branding: Mapped[Optional["TenantBranding"]] = relationship(
        back_populates="tenant", uselist=False, cascade="all, delete-orphan"
    )
    accounts: Mapped[List["Account"]] = relationship(
        back_populates="tenant", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Tenant {self.name!r} {self.id}>"


class TenantBranding(Base):
    """The login screen: logo, colours, who to call. **Publicly readable.**

    This is the one table in the schema a session with no tenant context can
    SELECT from, and that is a decision rather than an oversight. A phone opening
    ``veyviz://acme`` has to draw Acme's logo and support number before anybody
    has authenticated; the alternative is resolving a slug through a superuser
    connection on the unauthenticated path, which trades a published logo for a
    code path that bypasses every policy in the system.

    Nothing about a customer, a site, a hub or a person may be added here. If a
    field would embarrass an integrator by being visible to a competitor who
    guessed their slug, it belongs on :class:`Tenant`.

    This does publish every tenant's id, and that is not the boundary: the
    boundary is that a request's tenant is derived from its authenticated
    principal in one place and is never read from anything the client sends.
    Knowing a tenant id buys an attacker nothing unless they can already execute
    their own SQL as ``veyviz_app``, at which point the row level security was
    never the thing standing between them and the data.
    """

    __tablename__ = "tenant_branding"

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        primary_key=True,
    )
    #: URL-safe handle. The only key a client may present before authenticating.
    slug: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    logo_url: Mapped[Optional[str]] = mapped_column(Text)
    primary_color: Mapped[str] = mapped_column(
        String(7), nullable=False, server_default=text("'#1f6feb'")
    )
    secondary_color: Mapped[str] = mapped_column(
        String(7), nullable=False, server_default=text("'#0d1117'")
    )
    support_email: Mapped[Optional[str]] = mapped_column(Text)
    support_phone: Mapped[Optional[str]] = mapped_column(Text)
    support_url: Mapped[Optional[str]] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    tenant: Mapped["Tenant"] = relationship(back_populates="branding")

    __table_args__ = (
        CheckConstraint(
            "slug ~ '^[a-z0-9][a-z0-9-]{1,62}$'", name="tenant_branding_slug_shape"
        ),
        CheckConstraint(
            "primary_color ~ '^#[0-9a-fA-F]{6}$'",
            name="tenant_branding_primary_color_hex",
        ),
        CheckConstraint(
            "secondary_color ~ '^#[0-9a-fA-F]{6}$'",
            name="tenant_branding_secondary_color_hex",
        ),
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<TenantBranding {self.slug!r}>"


class Account(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, ActivatableMixin, Base):
    """A customer of an integrator. One household or one business."""

    __tablename__ = "accounts"

    name: Mapped[str] = mapped_column(Text, nullable=False)
    #: The integrator's own reference for this customer, from whatever CRM they
    #: already run. Not unique: two systems, two spellings, not our problem.
    external_ref: Mapped[Optional[str]] = mapped_column(Text)

    tenant: Mapped["Tenant"] = relationship(back_populates="accounts")
    sites: Mapped[List["Site"]] = relationship(
        back_populates="account", cascade="all, delete-orphan"
    )

    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="accounts_tenant_name_key"),
        # The target of the children's composite foreign key. This is what makes
        # a cross-tenant parent link impossible rather than merely unlikely.
        UniqueConstraint("id", "tenant_id", name="accounts_id_tenant_key"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Account {self.name!r} {self.id}>"


class Site(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    """One premises. A house, a shop, a floor of an office."""

    __tablename__ = "sites"

    account_id: Mapped[uuid.UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    address: Mapped[Optional[str]] = mapped_column(Text)
    #: IANA name. Alerts are quiet at night, and "night" is a local fact.
    timezone: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'Asia/Kolkata'")
    )

    account: Mapped["Account"] = relationship(back_populates="sites")
    hubs: Mapped[List["Hub"]] = relationship(
        back_populates="site", cascade="all, delete-orphan"
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["account_id", "tenant_id"],
            ["accounts.id", "accounts.tenant_id"],
            ondelete="CASCADE",
            name="sites_account_fkey",
        ),
        UniqueConstraint(
            "tenant_id", "account_id", "name", name="sites_account_name_key"
        ),
        UniqueConstraint("id", "tenant_id", name="sites_id_tenant_key"),
        Index("sites_account_idx", "account_id"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Site {self.name!r} {self.id}>"


class Hub(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, ActivatableMixin, Base):
    """The Home Assistant box in a house. Connects outbound; never accepts a call.

    ``last_seen_at`` and ``heartbeat_interval_s`` are the cloud half of the
    assurance promise: the hub posts, the cloud notices when it stops. There is
    no field here for reaching *into* the house, because there is no such path --
    the hub's ``cloud.py`` has no receive side at all.

    ``agent_token_hash`` is a hash. The credential itself is shown once at
    enrolment and never stored, so no query, dump or response body can leak it.
    """

    __tablename__ = "hubs"

    site_id: Mapped[uuid.UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    #: Printed on the box. Unique per tenant, not globally: two integrators may
    #: buy hardware from two suppliers with overlapping serial ranges.
    serial: Mapped[str] = mapped_column(Text, nullable=False)
    hardware_id: Mapped[Optional[str]] = mapped_column(Text)
    agent_token_hash: Mapped[Optional[str]] = mapped_column(Text)
    firmware_version: Mapped[Optional[str]] = mapped_column(Text)
    agent_version: Mapped[Optional[str]] = mapped_column(Text)
    #: How often this hub promises to check in. Two missed intervals is the
    #: trigger for telling the customer that monitoring is down.
    heartbeat_interval_s: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("300")
    )
    last_seen_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    enrolled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    site: Mapped["Site"] = relationship(back_populates="hubs")
    devices: Mapped[List["Device"]] = relationship(
        back_populates="hub", cascade="all, delete-orphan"
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["site_id", "tenant_id"],
            ["sites.id", "sites.tenant_id"],
            ondelete="CASCADE",
            name="hubs_site_fkey",
        ),
        UniqueConstraint("tenant_id", "serial", name="hubs_tenant_serial_key"),
        UniqueConstraint("id", "tenant_id", name="hubs_id_tenant_key"),
        CheckConstraint(
            "heartbeat_interval_s > 0", name="hubs_heartbeat_interval_positive"
        ),
        Index("hubs_site_idx", "site_id"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Hub {self.serial!r} {self.id}>"


class Device(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, ActivatableMixin, Base):
    """An ESP32 node behind a hub. The cloud knows it exists; it never drives it.

    This row is an inventory record -- what is installed where, which firmware,
    when it was last heard from. There is deliberately no ``state`` column and no
    ``desired_state`` column: a desired-state column in a cloud database is the
    first half of a cloud control path, and control does not traverse the cloud.
    """

    __tablename__ = "devices"

    hub_id: Mapped[uuid.UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    #: The node's own id on the LAN, as ESPHome knows it.
    node_id: Mapped[str] = mapped_column(Text, nullable=False)
    #: ``utility``, ``presence``, ``db_module`` -- the manifest's own vocabulary.
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    last_seen_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    hub: Mapped["Hub"] = relationship(back_populates="devices")

    __table_args__ = (
        ForeignKeyConstraint(
            ["hub_id", "tenant_id"],
            ["hubs.id", "hubs.tenant_id"],
            ondelete="CASCADE",
            name="devices_hub_fkey",
        ),
        UniqueConstraint(
            "tenant_id", "hub_id", "node_id", name="devices_hub_node_key"
        ),
        UniqueConstraint("id", "tenant_id", name="devices_id_tenant_key"),
        Index("devices_hub_idx", "hub_id"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Device {self.node_id!r} {self.id}>"


class User(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, ActivatableMixin, Base):
    """A person, inside exactly one tenant.

    The same human working for two integrators is two rows. Merging them would
    create one identity that spans the isolation boundary, and every such
    identity is a hole in it -- the moment a session can be "the same user" in
    two tenants, the tenant context stops being derivable from the login.

    Uniqueness of the email address is case-insensitive and scoped to the tenant,
    enforced by a functional unique index in the migration.
    """

    __tablename__ = "users"

    email: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    #: A hash. Never a password, never a token, never a recovery code.
    password_hash: Mapped[Optional[str]] = mapped_column(Text)
    phone: Mapped[Optional[str]] = mapped_column(Text)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    assignments: Mapped[List["RoleAssignment"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
        foreign_keys="[RoleAssignment.user_id, RoleAssignment.tenant_id]",
    )

    __table_args__ = (
        UniqueConstraint("id", "tenant_id", name="users_id_tenant_key"),
        # The case-insensitive uniqueness index lives only in the migration: it
        # is functional (``lower(email)``) and reproducing it here would invite
        # ``create_all`` to build a subtly different one.
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<User {self.email!r} {self.id}>"


class RoleAssignment(UUIDPrimaryKeyMixin, TenantScopedMixin, Base):
    """One person, one role, one scope, for one window of time.

    The window is the point. ``valid_from``/``valid_until``/``revoked_at`` are not
    advisory columns that some service is supposed to check -- they are inside
    the RLS policy. To ``veyviz_app``, a row whose window has closed does not
    exist, so no authorisation check anywhere in the application can find it and
    none of them has to remember to look at the dates.

    That is why a Guest is denied by the database and not by a sweeper: the
    denial happens at the instant ``now()`` passes ``valid_until``, in whichever
    transaction asks next, whether or not anything ran overnight.
    """

    __tablename__ = "role_assignments"

    user_id: Mapped[uuid.UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    role: Mapped[Role] = mapped_column(_pg_enum(Role, "veyviz_role"), nullable=False)
    scope_type: Mapped[ScopeType] = mapped_column(
        _pg_enum(ScopeType, "veyviz_scope"),
        nullable=False,
        server_default=text("'tenant'"),
    )
    #: The account, site or hub this grant is about. NULL exactly when the scope
    #: is the whole tenant, enforced by a CHECK.
    scope_id: Mapped[Optional[uuid.UUID]] = mapped_column(PgUUID(as_uuid=True))
    valid_from: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    #: NULL means open-ended, which a guest may not be: see the CHECK below.
    valid_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    #: Set to end a grant early. Ending a grant is an edit, never a delete: the
    #: row is the evidence that somebody had access between two instants.
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    granted_by: Mapped[Optional[uuid.UUID]] = mapped_column(PgUUID(as_uuid=True))
    note: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    user: Mapped["User"] = relationship(
        back_populates="assignments",
        foreign_keys="[RoleAssignment.user_id, RoleAssignment.tenant_id]",
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "tenant_id"],
            ["users.id", "users.tenant_id"],
            ondelete="CASCADE",
            name="role_assignments_user_fkey",
        ),
        ForeignKeyConstraint(
            ["granted_by", "tenant_id"],
            ["users.id", "users.tenant_id"],
            name="role_assignments_granted_by_fkey",
        ),
        CheckConstraint(
            "(scope_type = 'tenant') = (scope_id IS NULL)",
            name="role_assignments_scope_shape",
        ),
        CheckConstraint(
            "valid_until IS NULL OR valid_until > valid_from",
            name="role_assignments_window_ordered",
        ),
        # A guest pass with no closing time is not a guest pass. The database
        # refuses to store one, so "we forgot the expiry" is not a bug anyone can
        # write -- not in an endpoint, not in a script, not in a manual fix-up.
        CheckConstraint(
            "role <> 'guest' OR valid_until IS NOT NULL",
            name="role_assignments_guest_is_time_limited",
        ),
        Index("role_assignments_user_idx", "user_id"),
        Index("role_assignments_scope_idx", "scope_type", "scope_id"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<RoleAssignment {self.role} user={self.user_id}>"


#: Tables the tenant policy applies to. The isolation tests do not read this
#: list -- they walk PostgreSQL's own catalogue, so a table added by a later
#: migration and forgotten here is still checked. It is here for readers.
TENANT_SCOPED_TABLES: Final[tuple[str, ...]] = (
    "tenants",
    "accounts",
    "sites",
    "hubs",
    "devices",
    "users",
    "role_assignments",
)

#: The deliberate exception, and the whole of it. See :class:`TenantBranding`.
PUBLIC_TABLES: Final[tuple[str, ...]] = ("tenant_branding",)
