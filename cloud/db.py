"""Engines, sessions, and the one place a tenant context is ever set.

WHERE THE TENANT CONTEXT LIVES, AND WHY IT LIVES THERE
------------------------------------------------------
PostgreSQL enforces isolation by comparing ``tenant_id`` against the session GUC
``veyviz.tenant_id``. Something has to set that GUC, and *where* it is set is the
whole difference between working isolation and a leak that shows up once a month
in production and never in a test.

Three places it could live, and why two of them are wrong:

* **A Python ``ContextVar``.** Wrong. The database cannot read it, so every query
  would still need the application to translate it into a filter -- which is the
  forgotten ``WHERE`` clause this phase exists to eliminate.

* **A session-level ``SET`` issued at connection checkout.** Wrong, and this is
  the failure that actually happens. A pooled connection outlives the request
  that borrowed it. If request A does ``SET veyviz.tenant_id = <A>`` and then
  raises before its cleanup runs -- or the framework's cleanup runs on a
  different task, or the connection is invalidated and re-checked-out, or someone
  adds a ``return`` above the reset -- the next request gets a connection already
  carrying tenant A. It then reads and, worse, *writes* as tenant A while
  believing it is tenant B. Nothing in the schema can catch that, because from
  the database's point of view the query is perfectly legitimate.

* **A transaction-local ``set_config(..., true)``.** Correct, and what this module
  does. ``SET LOCAL`` semantics mean PostgreSQL itself reverts the value at
  ``COMMIT`` or ``ROLLBACK``. There is no cleanup code that can be skipped,
  because the cleanup is the transaction ending, and a transaction always ends.
  A connection cannot return to the pool carrying a tenant, because it cannot
  return to the pool inside a transaction.

Two further belts on top of that brace:

* The setting is applied from a SQLAlchemy ``after_begin`` hook, so it is
  re-applied to *every* transaction the session opens. Code that commits
  mid-request and keeps working does not silently continue with no tenant.
* A pool ``checkin`` listener issues ``RESET ALL``, so even a connection that
  somehow acquired a session-level setting is scrubbed before reuse.
  ``test_tenant_context_does_not_leak_across_pooled_connections`` pins a pool to
  a single connection and proves the scrub.

THE THREE ROLES
---------------
``DbRole.APP``       ``veyviz_app``       -- every request-handling path.
``DbRole.ADMIN``     ``veyviz_admin_app`` -- the integrator's own console. Same
                     tenant isolation; additionally allowed to read role
                     assignments whose validity window has closed.
``DbRole.PLATFORM``  a superuser -- provisioning a new integrator, and nothing
                     else. It is not tenant-scoped and it bypasses RLS, so every
                     use of :func:`platform_session` should be visible in a diff
                     and rare. No request handler may call it.

On wall-clock time: unlike ``sim/`` and ``hub/``, this service *is* the real
world's clock -- a guest pass expires at a real instant and ``now()`` in a policy
is the transaction timestamp. ``tools/check_no_wallclock.py`` deliberately does
not scan ``cloud/``.
"""

from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Dict, Final, Iterator, Optional, Union
from uuid import UUID

from sqlalchemy import event, text
from sqlalchemy.engine import Connection, Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

_LOG = logging.getLogger("veyviz.cloud.db")

#: The session variable every RLS policy in ``001_tenancy.sql`` reads. Changing
#: this string means changing the migrations too, so it is defined once.
TENANT_GUC: Final[str] = "veyviz.tenant_id"

#: Defaults for the local development cluster. Overridden by environment in any
#: deployment; there is no password here because there is no secret in source.
DEFAULT_HOST: Final[str] = os.environ.get("VEYVIZ_PG_HOST", "/tmp")
DEFAULT_PORT: Final[int] = int(os.environ.get("VEYVIZ_PG_PORT", "5433"))
DEFAULT_DATABASE: Final[str] = os.environ.get("VEYVIZ_PG_DATABASE", "veyviz")
DEFAULT_PLATFORM_USER: Final[str] = os.environ.get("VEYVIZ_PG_SUPERUSER", "postgres")

APP_ROLE: Final[str] = "veyviz_app"
ADMIN_ROLE: Final[str] = "veyviz_admin_app"

__all__ = [
    "TENANT_GUC",
    "APP_ROLE",
    "ADMIN_ROLE",
    "DbRole",
    "DatabaseSettings",
    "TenantContextError",
    "DatabaseNotConfigured",
    "build_url",
    "default_platform_url",
    "settings_from_env",
    "configure",
    "current_settings",
    "dispose",
    "get_engine",
    "get_sessionmaker",
    "set_tenant",
    "current_tenant",
    "tenant_session",
    "tenant_connection",
    "platform_session",
    "platform_connection",
    "open_tenant_session",
    "provision_tenant",
]


class TenantContextError(RuntimeError):
    """A tenant-scoped operation was attempted without a usable tenant id."""


class DatabaseNotConfigured(RuntimeError):
    """:func:`configure` has not been called and the environment says nothing."""


class DbRole(str, Enum):
    """Which database login to connect as. Not an application permission."""

    APP = "app"
    ADMIN = "admin"
    PLATFORM = "platform"


# ------------------------------------------------------------------ settings


def build_url(
    *,
    database: str = DEFAULT_DATABASE,
    user: str = APP_ROLE,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    password: Optional[str] = None,
    driver: str = "postgresql+psycopg",
) -> str:
    """A SQLAlchemy URL for this cluster.

    A host beginning with ``/`` is a Unix socket directory, which libpq wants as
    a query parameter rather than as a hostname; getting that wrong produces a
    DNS error that reads as if the database were down.
    """
    credentials = user if not password else f"{user}:{password}"
    if host.startswith("/"):
        return f"{driver}://{credentials}@/{database}?host={host}&port={port}"
    return f"{driver}://{credentials}@{host}:{port}/{database}"


def default_platform_url() -> str:
    """Superuser URL, from the environment or the local development cluster."""
    from_env = os.environ.get("VEYVIZ_PLATFORM_DATABASE_URL")
    if from_env:
        return from_env
    return build_url(user=DEFAULT_PLATFORM_USER)


@dataclass(frozen=True)
class DatabaseSettings:
    """Everything needed to reach the database, one URL per role."""

    app_url: str
    admin_url: str
    platform_url: str
    echo: bool = False
    pool_size: int = 5
    max_overflow: int = 5
    pool_timeout: float = 10.0
    pool_recycle: int = 1800

    def url_for(self, role: DbRole) -> str:
        if role is DbRole.APP:
            return self.app_url
        if role is DbRole.ADMIN:
            return self.admin_url
        return self.platform_url


def settings_from_env() -> DatabaseSettings:
    """Build settings from ``VEYVIZ_*`` environment variables.

    ``VEYVIZ_DATABASE_URL`` is the only one a normal deployment must set; the
    admin and platform URLs are derived from it by swapping the user, which keeps
    "three roles, one cluster, one database" true by construction.
    """
    app_url = os.environ.get("VEYVIZ_DATABASE_URL") or build_url()
    admin_url = os.environ.get("VEYVIZ_ADMIN_DATABASE_URL") or _swap_user(
        app_url, ADMIN_ROLE
    )
    platform_url = os.environ.get("VEYVIZ_PLATFORM_DATABASE_URL") or _swap_user(
        app_url, DEFAULT_PLATFORM_USER
    )
    return DatabaseSettings(
        app_url=app_url,
        admin_url=admin_url,
        platform_url=platform_url,
        echo=os.environ.get("VEYVIZ_DB_ECHO", "").lower() in {"1", "true", "yes"},
    )


def _swap_user(url: str, user: str) -> str:
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(url)
    host = parts.hostname or ""
    port = f":{parts.port}" if parts.port else ""
    netloc = f"{user}@{host}{port}" if (host or port) else f"{user}@"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


# ------------------------------------------------------------ engine registry

_lock = threading.RLock()
_settings: Optional[DatabaseSettings] = None
_engines: Dict[DbRole, Engine] = {}
_sessionmakers: Dict[DbRole, sessionmaker[Session]] = {}


def configure(
    settings: Optional[DatabaseSettings] = None, /, **overrides: Any
) -> DatabaseSettings:
    """Point this process at a database. Disposes any engines already built.

    Called once at startup, and once per test session by ``cloud/tests/conftest``
    so that every module under test talks to the throwaway database rather than
    to whatever ``VEYVIZ_DATABASE_URL`` happened to hold.
    """
    global _settings
    with _lock:
        base = settings if settings is not None else (_settings or settings_from_env())
        new = replace(base, **overrides) if overrides else base
        _dispose_locked()
        _settings = new
        return new


def current_settings() -> DatabaseSettings:
    """The settings in force, initialising from the environment if needed."""
    global _settings
    with _lock:
        if _settings is None:
            _settings = settings_from_env()
        return _settings


def dispose() -> None:
    """Close every pooled connection. Safe to call more than once."""
    with _lock:
        _dispose_locked()


def _dispose_locked() -> None:
    for engine in _engines.values():
        engine.dispose()
    _engines.clear()
    _sessionmakers.clear()


def get_engine(role: DbRole = DbRole.APP) -> Engine:
    """The engine for ``role``, built on first use and cached."""
    with _lock:
        existing = _engines.get(role)
        if existing is not None:
            return existing
        settings = current_settings()
        url = settings.url_for(role)
        if not url:
            raise DatabaseNotConfigured(f"no database URL configured for {role.value}")
        engine = create_engine(
            url,
            echo=settings.echo,
            pool_size=settings.pool_size,
            max_overflow=settings.max_overflow,
            pool_timeout=settings.pool_timeout,
            pool_recycle=settings.pool_recycle,
            pool_pre_ping=True,
            future=True,
        )
        _install_pool_scrub(engine)
        _engines[role] = engine
        return engine


def get_sessionmaker(role: DbRole = DbRole.APP) -> "sessionmaker[Session]":
    with _lock:
        existing = _sessionmakers.get(role)
        if existing is not None:
            return existing
        factory = sessionmaker(
            bind=get_engine(role), expire_on_commit=False, future=True
        )
        _sessionmakers[role] = factory
        return factory


def _install_pool_scrub(engine: Engine) -> None:
    """Reset every session-level setting when a connection goes back in the pool.

    Redundant with ``SET LOCAL`` on the happy path, and that is the point: this
    is the layer that catches the connection some future code path set a
    *session-level* tenant on. ``RESET ALL`` is cheap -- no round trip beyond the
    one it costs -- and a connection that cannot be scrubbed is invalidated
    rather than handed to the next request in an unknown state.
    """

    @event.listens_for(engine, "checkin")
    def _scrub(dbapi_connection: Any, connection_record: Any) -> None:
        try:
            with dbapi_connection.cursor() as cursor:
                cursor.execute("RESET ALL")
            # RESET is transactional like SET, so it has to be committed. The
            # pool has already rolled the connection back by the time checkin
            # fires, so this commits nothing but the reset itself -- and it
            # leaves the connection IDLE rather than parked in a transaction the
            # next borrower would inherit.
            dbapi_connection.commit()
        except Exception:  # pragma: no cover - a dead connection is the pool's job
            _LOG.debug("could not scrub a connection on checkin; discarding it")
            connection_record.invalidate()


# --------------------------------------------------------- the tenant context


def _coerce_tenant(tenant_id: Union[str, UUID, None]) -> UUID:
    if tenant_id is None:
        raise TenantContextError("a tenant id is required; there is no default tenant")
    if isinstance(tenant_id, UUID):
        return tenant_id
    try:
        return UUID(str(tenant_id))
    except (ValueError, AttributeError, TypeError) as exc:
        raise TenantContextError(f"not a tenant id: {tenant_id!r}") from exc


def set_tenant(connection: Connection, tenant_id: Union[str, UUID]) -> UUID:
    """Bind this *transaction* to a tenant. Reverts at COMMIT or ROLLBACK.

    The third argument to ``set_config`` is ``is_local``. It is the reason this
    module is short: PostgreSQL, not Python, undoes the setting, and it undoes it
    on every path out of the transaction including the ones nobody wrote code
    for.

    A bound parameter carries the id, so a tenant id is never string-formatted
    into SQL -- and because the value is cast to ``uuid`` by the policy's helper
    function, anything that is not a uuid fails here rather than silently
    matching nothing.
    """
    tenant = _coerce_tenant(tenant_id)
    if not connection.in_transaction():
        # SET LOCAL outside a transaction block is a documented no-op in
        # PostgreSQL: it would appear to succeed and then apply to nothing.
        raise TenantContextError(
            "set_tenant requires an open transaction; a transaction-local "
            "setting outside one silently applies to nothing"
        )
    connection.execute(
        text(f"SELECT set_config('{TENANT_GUC}', :tenant_id, true)"),
        {"tenant_id": str(tenant)},
    )
    return tenant


def current_tenant(connection: Connection) -> Optional[UUID]:
    """What the database believes the current tenant to be. ``None`` if unset."""
    raw = connection.execute(
        text(f"SELECT nullif(current_setting('{TENANT_GUC}', true), '')")
    ).scalar()
    return UUID(raw) if raw else None


@contextmanager
def tenant_session(
    tenant_id: Union[str, UUID], *, role: DbRole = DbRole.APP
) -> Iterator[Session]:
    """A committed-on-success ORM session bound to one tenant.

    The binding is re-applied by an ``after_begin`` hook rather than once at the
    top, so a caller that commits half way through and carries on is still inside
    the tenant on the next statement instead of quietly seeing nothing.

    Raises:
        TenantContextError: if ``tenant_id`` is missing or malformed. There is no
            "no tenant" session on purpose: a caller that does not know which
            tenant it is serving must not reach the database at all.
    """
    tenant = _coerce_tenant(tenant_id)
    session = get_sessionmaker(role)()
    session.info["tenant_id"] = tenant

    @event.listens_for(session, "after_begin")
    def _apply_tenant(
        session_: Session, transaction: Any, connection: Connection
    ) -> None:
        connection.execute(
            text(f"SELECT set_config('{TENANT_GUC}', :tenant_id, true)"),
            {"tenant_id": str(tenant)},
        )

    try:
        session.begin()
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        event.remove(session, "after_begin", _apply_tenant)
        session.close()


@contextmanager
def tenant_connection(
    tenant_id: Union[str, UUID], *, role: DbRole = DbRole.APP
) -> Iterator[Connection]:
    """A Core connection inside a transaction bound to one tenant.

    For raw SQL -- reporting queries, bulk ingest -- where an ORM session buys
    nothing. Isolation is identical, because it is the database doing it.
    """
    tenant = _coerce_tenant(tenant_id)
    engine = get_engine(role)
    with engine.connect() as connection:
        with connection.begin():
            set_tenant(connection, tenant)
            yield connection


@contextmanager
def platform_session() -> Iterator[Session]:
    """A session that is **not** tenant-scoped. Provisioning only.

    This connects as a superuser and therefore bypasses every policy in the
    schema. It exists because creating an integrator is the one operation that
    logically precedes the existence of a tenant context, and pretending
    otherwise would mean a policy loophole that every request could use.

    No request handler may call this. It is deliberately verbose to type and
    deliberately easy to grep for at review time.
    """
    session = get_sessionmaker(DbRole.PLATFORM)()
    try:
        session.begin()
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def platform_connection() -> Iterator[Connection]:
    """Core equivalent of :func:`platform_session`. Provisioning only."""
    engine = get_engine(DbRole.PLATFORM)
    with engine.connect() as connection:
        with connection.begin():
            yield connection


def open_tenant_session(
    tenant_id: Union[str, UUID], *, role: DbRole = DbRole.APP
) -> Iterator[Session]:
    """FastAPI dependency: one tenant-bound session per request.

    Wire it up so the tenant comes from the authenticated principal and from
    nowhere else -- never from a path parameter, a query string or a header the
    client controls::

        def db(principal: Principal = Depends(current_principal)) -> Iterator[Session]:
            yield from open_tenant_session(principal.tenant_id)

        @router.get("/sites")
        def list_sites(session: Session = Depends(db)) -> list[SiteOut]:
            # No tenant filter here, and none is missing. The database applies it.
            return [SiteOut.model_validate(s) for s in session.query(Site).all()]

    The dependency's ``yield`` is inside the context manager, so FastAPI's
    teardown ends the transaction -- and ending the transaction is what clears
    the tenant setting.
    """
    with tenant_session(tenant_id, role=role) as session:
        yield session


# ------------------------------------------------------------- provisioning


def provision_tenant(
    session: Session,
    *,
    name: str,
    slug: str,
    display_name: Optional[str] = None,
    logo_url: Optional[str] = None,
    primary_color: str = "#1f6feb",
    secondary_color: str = "#0d1117",
    support_email: Optional[str] = None,
    support_phone: Optional[str] = None,
    support_url: Optional[str] = None,
) -> UUID:
    """Create an integrator and its public branding row. Returns the tenant id.

    Takes a session rather than opening one, so the caller has to have decided --
    visibly, in their own code -- that they are on the provisioning path. In
    practice that session comes from :func:`platform_session`.

    Every tenant gets a branding row here and not later, because the branding row
    carries the ``slug`` a login screen resolves before it has any tenant context.
    A tenant without one is a tenant nobody can log in to.
    """
    from cloud.models.tenancy import Tenant, TenantBranding

    tenant = Tenant(name=name)
    session.add(tenant)
    session.flush()
    session.add(
        TenantBranding(
            tenant_id=tenant.id,
            slug=slug,
            display_name=display_name or name,
            logo_url=logo_url,
            primary_color=primary_color,
            secondary_color=secondary_color,
            support_email=support_email,
            support_phone=support_phone,
            support_url=support_url,
        )
    )
    session.flush()
    return tenant.id
