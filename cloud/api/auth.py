"""Identity: who is calling, which integrator they belong to, what they may do.

This module is the base of ``cloud/api``. Nothing here imports another router;
``tenants.py`` and ``branding.py`` import *from* here. That direction is not
tidiness -- it is what makes "the tenant context comes from one place" a fact a
reader can check, because there is exactly one function in the service that turns
a request into a tenant id and every other module reaches the database through
it.

THE ONE RULE THIS MODULE EXISTS TO ENFORCE
------------------------------------------
**A request's tenant is derived from a value the server itself signed, and from
nothing else.** Not from a path parameter, not from a query string, not from a
header, and above all not from a ``tenant_id`` in a JSON body. A ``tenant_id``
arriving in a request is an attacker's field: there is no legitimate caller who
knows their own tenant id better than we do. Write schemas in this package
therefore set ``extra="forbid"``, so a body carrying one is a 422 rather than a
field somebody might later decide to read.

The chain is: bearer token -> HMAC verification -> ``tenant_id`` claim ->
:func:`cloud.db.open_tenant_session` -> ``SET LOCAL veyviz.tenant_id`` -> every
policy in ``001_tenancy.sql``. A handler that forgets a ``WHERE`` clause sees its
own tenant's rows anyway, because the database is doing the filtering.

WHY THE TOKEN CARRIES NO ROLES
------------------------------
It would be cheaper to stamp the caller's roles into the token at login and trust
them for the next twelve hours. That is exactly the design the contract forbids:
a Guest whose window closed at 18:00 would keep a token saying ``guest`` until it
expired, and the only way to stop them would be a revocation sweep -- "a cron job
that might not have run".

So the token carries two claims that cannot change (``tenant_id``, ``user_id``)
and an expiry, and **authority is re-derived from the database on every single
request**. The re-derivation is an ordinary ``SELECT`` against
``role_assignments``, whose RLS policy already hides rows whose window has closed
or been revoked. A guest whose pass expired one second ago therefore resolves to
zero grants on their next call, and zero grants is a denial -- decided by
PostgreSQL, in the same transaction as the read, with nothing scheduled and
nothing to forget.

The corollary is that there is no logout endpoint. A stateless token cannot be
recalled, and an endpoint that pretended to would be a lie told to an auditor.
Ending someone's access means revoking their grant (``DELETE /v1/tenant/grants/
{id}``), which takes effect on their next request through the same policy.

SECRETS
-------
There is no secret in this file. The signing key comes from
``VEYVIZ_SESSION_SECRET``; when it is unset the process mints a random one at
startup and says so, which means tokens do not survive a restart. That is the
correct failure direction: a misconfigured deployment logs everybody out rather
than signing tokens with a key that is printed in a public repository.

Passwords are stored as PBKDF2-HMAC-SHA256 with a per-row salt and the iteration
count encoded in the stored string, so raising the cost later does not invalidate
existing hashes. No response model in this package has a ``password_hash``,
``agent_token_hash`` or secret field, and ``test_no_response_body_carries_a_
stored_credential`` walks the live responses to keep it that way.

WHAT IS NOT HERE
----------------
Nothing that switches a load. This service carries identity, alerts and history;
control does not traverse the cloud, and ``test_no_identity_endpoint_can_actuate_
a_load`` reads this package's own routing table and AST to prove it.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import (
    Any,
    Callable,
    Final,
    FrozenSet,
    Iterator,
    List,
    Mapping,
    Optional,
    Tuple,
)
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from cloud.db import DbRole, get_sessionmaker, open_tenant_session, tenant_session
from cloud.models import Role, RoleAssignment, ScopeType, TenantBranding, User

_LOG = logging.getLogger("veyviz.cloud.api.auth")

__all__ = [
    "AuthSettings",
    "BrandingOut",
    "Capability",
    "CAPABILITIES",
    "GRANTABLE_BY",
    "Grant",
    "GrantOut",
    "InvalidToken",
    "LoginRequest",
    "LoginResponse",
    "Principal",
    "PrincipalOut",
    "TokenClaims",
    "UNPROCESSABLE",
    "configure_auth",
    "current_auth_settings",
    "current_principal",
    "hash_password",
    "issue_token",
    "load_branding_by_slug",
    "load_branding_for_tenant",
    "load_principal",
    "public_session",
    "read_token",
    "requires",
    "router",
    "tenant_admin_session",
    "tenant_db",
    "verify_password",
]

# --------------------------------------------------------------------- shapes

#: Token wire format: ``veyviz1.<payload>.<signature>``. The version prefix is
#: not decoration: it is what lets a future key rotation or claim change be
#: rejected explicitly instead of failing as a corrupt signature.
TOKEN_PREFIX: Final[str] = "veyviz1"

#: PBKDF2 marker in a stored hash. The parameters travel with the hash, so the
#: cost can be raised for new passwords without locking out old ones.
PASSWORD_SCHEME: Final[str] = "pbkdf2_sha256"

#: Cheap sanity check on an address. Deliberately permissive -- rejecting an
#: address that is unusual but real is a support call, and the address is not a
#: security boundary. Uniqueness is the database's job, case-insensitively.
EMAIL_PATTERN: Final[str] = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"

#: A signing key shorter than this is not a key. Refusing at configuration time
#: means the deployment fails loudly rather than issuing forgeable tokens.
MIN_SECRET_BYTES: Final[int] = 16

#: 422, written as a number. Starlette renamed its constant for this code and
#: deprecated the old spelling; pinning to either name would make this package
#: fail on one version of the library or warn on the other, and the number has
#: not changed since 1999.
UNPROCESSABLE: Final[int] = 422


class InvalidToken(Exception):
    """A bearer token was absent, malformed, forged or expired."""


class Capability(str, Enum):
    """What a caller may do, independent of which role granted it.

    Endpoints depend on capabilities rather than on roles so that adding a role
    later is a line in :data:`CAPABILITIES` instead of an edit to every handler
    -- and so that the question "who can do this" has one answer in one table.
    """

    READ_TENANT = "read_tenant"
    MANAGE_TENANT = "manage_tenant"
    MANAGE_BRANDING = "manage_branding"
    READ_PEOPLE = "read_people"
    MANAGE_PEOPLE = "manage_people"
    MANAGE_GRANTS = "manage_grants"


#: The seven roles the contract names, and what each one may do.
#:
#: ``GUEST`` and ``CARETAKER`` hold nothing here on purpose. A guest can
#: authenticate and see the branding of the house that let them in; they cannot
#: enumerate the household, and they certainly cannot issue a pass to somebody
#: else. ``INSTALLER`` and ``TECHNICIAN`` are the integrator's field staff: they
#: may see who is on a site to do their job, and may not change it.
CAPABILITIES: Final[Mapping[Role, FrozenSet[Capability]]] = {
    Role.TENANT_ADMIN: frozenset(Capability),
    Role.OWNER: frozenset(
        {
            Capability.READ_TENANT,
            Capability.READ_PEOPLE,
            Capability.MANAGE_PEOPLE,
            Capability.MANAGE_GRANTS,
        }
    ),
    Role.INSTALLER: frozenset({Capability.READ_TENANT, Capability.READ_PEOPLE}),
    Role.TECHNICIAN: frozenset({Capability.READ_TENANT}),
    Role.FAMILY: frozenset({Capability.READ_TENANT}),
    Role.CARETAKER: frozenset(),
    Role.GUEST: frozenset(),
}

#: Which roles a holder of a role may hand out. An Owner runs their own
#: household -- family, guests, the person who feeds the cat -- and cannot
#: promote anybody to the integrator's own staff. Only a TenantAdmin can create
#: another TenantAdmin, an Installer or a Technician, because those three reach
#: across customers.
GRANTABLE_BY: Final[Mapping[Role, FrozenSet[Role]]] = {
    Role.TENANT_ADMIN: frozenset(Role),
    Role.OWNER: frozenset({Role.FAMILY, Role.GUEST, Role.CARETAKER}),
    Role.INSTALLER: frozenset(),
    Role.TECHNICIAN: frozenset(),
    Role.FAMILY: frozenset(),
    Role.CARETAKER: frozenset(),
    Role.GUEST: frozenset(),
}


# ------------------------------------------------------------------ settings


@dataclass(frozen=True)
class AuthSettings:
    """Signing key and cost parameters. Built from the environment, never here."""

    secret: bytes
    #: How long a freshly issued token lives. Twelve hours: long enough that a
    #: phone is not re-authenticating all day, short enough that a stolen token
    #: is not a permanent key. Guest tokens are capped shorter -- see
    #: :func:`_token_horizon`.
    token_ttl_s: int = 12 * 60 * 60
    #: PBKDF2 rounds for *new* passwords. Existing hashes carry their own count.
    pbkdf2_iterations: int = 210_000
    #: Clock slack accepted on an expiry, for hosts whose NTP disagrees a little.
    leeway_s: int = 30

    def __post_init__(self) -> None:
        if len(self.secret) < MIN_SECRET_BYTES:
            raise ValueError(
                "the session signing secret must be at least "
                f"{MIN_SECRET_BYTES} bytes; a short key is a forgeable token"
            )
        if self.token_ttl_s <= 0:
            raise ValueError("token_ttl_s must be positive")
        if self.pbkdf2_iterations < 1_000:
            raise ValueError("pbkdf2_iterations is implausibly low")


def settings_from_env() -> AuthSettings:
    """Build :class:`AuthSettings` from ``VEYVIZ_*``.

    A missing ``VEYVIZ_SESSION_SECRET`` produces a random per-process key and a
    warning rather than a default constant. Every token this process issued dies
    with it, which is inconvenient and safe; a constant in source would be
    convenient and would let anyone holding the repository mint an Owner.
    """
    raw = os.environ.get("VEYVIZ_SESSION_SECRET")
    if raw:
        secret = raw.encode("utf-8")
    else:
        secret = secrets.token_bytes(32)
        _LOG.warning(
            "VEYVIZ_SESSION_SECRET is unset; signing sessions with an ephemeral "
            "key. Tokens will not survive a restart of this process."
        )
    return AuthSettings(
        secret=secret,
        token_ttl_s=int(os.environ.get("VEYVIZ_SESSION_TTL_S", 12 * 60 * 60)),
        pbkdf2_iterations=int(os.environ.get("VEYVIZ_PBKDF2_ITERATIONS", 210_000)),
    )


_settings_lock = threading.RLock()
_settings: Optional[AuthSettings] = None


def configure_auth(
    settings: Optional[AuthSettings] = None, /, **overrides: Any
) -> AuthSettings:
    """Install auth settings for this process. Returns what is now in force."""
    global _settings
    with _settings_lock:
        base = settings if settings is not None else (_settings or settings_from_env())
        _settings = replace(base, **overrides) if overrides else base
        return _settings


def current_auth_settings() -> AuthSettings:
    """Settings in force, initialising from the environment on first use."""
    global _settings
    with _settings_lock:
        if _settings is None:
            _settings = settings_from_env()
        return _settings


# ------------------------------------------------------------------ passwords


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def hash_password(password: str, *, iterations: Optional[int] = None) -> str:
    """Derive a storable hash. Returns ``scheme$rounds$salt$digest``.

    The parameters are part of the string so that verification never has to
    guess what the cost was when the row was written -- which is what makes
    raising the cost a configuration change rather than a migration.
    """
    if not password:
        raise ValueError("refusing to hash an empty password")
    rounds = iterations or current_auth_settings().pbkdf2_iterations
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, rounds)
    return f"{PASSWORD_SCHEME}${rounds}${_b64(salt)}${_b64(digest)}"


def verify_password(password: Optional[str], stored: Optional[str]) -> bool:
    """Constant-time check of ``password`` against a stored hash.

    ``None`` for either argument is False, not an error: a user row with no
    ``password_hash`` is a person who has been created but cannot sign in yet,
    and that is an ordinary state rather than a bug.
    """
    if not password or not stored:
        return False
    try:
        scheme, rounds, salt, digest = stored.split("$", 3)
    except ValueError:
        return False
    if scheme != PASSWORD_SCHEME:
        return False
    try:
        expected = _unb64(digest)
        candidate = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), _unb64(salt), int(rounds)
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(candidate, expected)


_dummy_hash_cache: Optional[str] = None


def _dummy_verify(password: str) -> None:
    """Burn the same work as a real verification, for an address we do not have.

    Without this, "no such user" answers measurably faster than "wrong password"
    and the login endpoint becomes an address oracle for anyone with a stopwatch.
    """
    global _dummy_hash_cache
    if _dummy_hash_cache is None:
        _dummy_hash_cache = hash_password(secrets.token_urlsafe(16))
    verify_password(password, _dummy_hash_cache)


# --------------------------------------------------------------------- tokens


@dataclass(frozen=True)
class TokenClaims:
    """What a verified token asserts. Only the server ever writes these."""

    tenant_id: UUID
    user_id: UUID
    issued_at: datetime
    expires_at: datetime
    jti: str


def issue_token(
    *,
    tenant_id: UUID,
    user_id: UUID,
    expires_at: datetime,
    issued_at: Optional[datetime] = None,
    settings: Optional[AuthSettings] = None,
) -> str:
    """Mint a signed bearer token. Nothing is stored; the signature is the proof."""
    conf = settings or current_auth_settings()
    now = issued_at or datetime.now(timezone.utc)
    payload = {
        "v": 1,
        "t": str(tenant_id),
        "u": str(user_id),
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
        # A unique id per token so two tokens minted in the same second for the
        # same person are distinguishable in a log.
        "jti": secrets.token_urlsafe(9),
    }
    body = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    signed = f"{TOKEN_PREFIX}.{body}"
    signature = hmac.new(conf.secret, signed.encode("ascii"), hashlib.sha256).digest()
    return f"{signed}.{_b64(signature)}"


def read_token(
    token: str,
    *,
    settings: Optional[AuthSettings] = None,
    now: Optional[datetime] = None,
) -> TokenClaims:
    """Verify a token and return its claims.

    The signature is checked *before* the payload is parsed, so a forged body is
    never interpreted -- not even far enough to read a tenant id out of it.

    Raises:
        InvalidToken: for anything at all: wrong shape, wrong version, bad
            signature, unparseable payload, or an expiry that has passed. The
            caller turns every one of them into the same 401, because telling an
            attacker *which* of their guesses was closer is free help.
    """
    conf = settings or current_auth_settings()
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != TOKEN_PREFIX:
        raise InvalidToken("not a veyviz session token")
    signed = f"{parts[0]}.{parts[1]}"
    expected = hmac.new(conf.secret, signed.encode("ascii"), hashlib.sha256).digest()
    try:
        presented = _unb64(parts[2])
    except (ValueError, TypeError) as exc:
        raise InvalidToken("unreadable signature") from exc
    if not hmac.compare_digest(presented, expected):
        raise InvalidToken("signature does not verify")

    try:
        payload = json.loads(_unb64(parts[1]))
        tenant_id = UUID(str(payload["t"]))
        user_id = UUID(str(payload["u"]))
        issued_at = datetime.fromtimestamp(int(payload["iat"]), tz=timezone.utc)
        expires_at = datetime.fromtimestamp(int(payload["exp"]), tz=timezone.utc)
        version = int(payload["v"])
        jti = str(payload["jti"])
    except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        raise InvalidToken("malformed claims") from exc
    if version != 1:
        raise InvalidToken(f"unsupported token version {version}")

    moment = now or datetime.now(timezone.utc)
    if expires_at + timedelta(seconds=conf.leeway_s) <= moment:
        raise InvalidToken("token has expired")
    return TokenClaims(
        tenant_id=tenant_id,
        user_id=user_id,
        issued_at=issued_at,
        expires_at=expires_at,
        jti=jti,
    )


# ------------------------------------------------------------- the principal


@dataclass(frozen=True)
class Grant:
    """One live role assignment, as the database currently sees it.

    Every instance of this class came back through the ``role_assignments``
    SELECT policy, which means its window was open at the instant the
    transaction read it. There is no ``is_expired`` here because an expired
    grant never becomes one of these.
    """

    id: UUID
    role: Role
    scope_type: ScopeType
    scope_id: Optional[UUID]
    valid_until: Optional[datetime]


@dataclass(frozen=True)
class Principal:
    """The authenticated caller, resolved fresh on every request."""

    tenant_id: UUID
    user_id: UUID
    email: str
    display_name: str
    grants: Tuple[Grant, ...]

    @property
    def roles(self) -> FrozenSet[Role]:
        return frozenset(grant.role for grant in self.grants)

    @property
    def capabilities(self) -> FrozenSet[Capability]:
        allowed: FrozenSet[Capability] = frozenset()
        for role in self.roles:
            allowed |= CAPABILITIES.get(role, frozenset())
        return allowed

    def has(self, capability: Capability) -> bool:
        return capability in self.capabilities

    def may_grant(self, role: Role) -> bool:
        """Can this caller hand out ``role``?"""
        for held in self.roles:
            if role in GRANTABLE_BY.get(held, frozenset()):
                return True
        return False

    def grants_with(self, capability: Capability) -> Tuple[Grant, ...]:
        """The grants that are the *reason* this caller holds ``capability``.

        Used for scope checks: an Owner of one account may issue a pass inside
        that account and nowhere else, so the endpoint has to know which of the
        caller's grants is doing the authorising.
        """
        return tuple(
            grant
            for grant in self.grants
            if capability in CAPABILITIES.get(grant.role, frozenset())
        )


def load_principal(session: Session, user_id: UUID) -> Optional[Principal]:
    """Resolve a user and their live grants inside an already-bound session.

    ``session`` must already carry the tenant context; every query below is
    written with no tenant predicate precisely because adding one would hide
    whether the policy is doing its job. A ``user_id`` belonging to another
    integrator simply is not found.

    Returns ``None`` when the person cannot act right now -- unknown, deactivated
    or holding no grant whose window is open. All three are the same answer to
    the caller, and the third is how an expired Guest is denied.
    """
    user = session.get(User, user_id)
    if user is None or not user.is_active:
        return None
    rows: List[RoleAssignment] = (
        session.query(RoleAssignment)
        .filter(RoleAssignment.user_id == user_id)
        .order_by(RoleAssignment.created_at)
        .all()
    )
    if not rows:
        # No *visible* assignment. The row may exist with a closed window; the
        # policy hid it, and a person with no live grant has no authority.
        return None
    grants = tuple(
        Grant(
            id=row.id,
            role=row.role,
            scope_type=row.scope_type,
            scope_id=row.scope_id,
            valid_until=row.valid_until,
        )
        for row in rows
    )
    return Principal(
        tenant_id=user.tenant_id,
        user_id=user.id,
        email=user.email,
        display_name=user.display_name,
        grants=grants,
    )


# ------------------------------------------------- the unauthenticated posture


@contextmanager
def public_session() -> Iterator[Session]:
    """A ``veyviz_app`` session with **no tenant context at all**.

    Used by exactly two paths: resolving a slug on the login screen, and serving
    ``GET /v1/branding/{slug}``. Both happen before anybody has authenticated, so
    there is no principal to take a tenant from -- and taking one from the
    request would be the exact mistake this service is built to make impossible.

    What such a session can read is decided by PostgreSQL, not by care taken
    here: ``veyviz_current_tenant()`` is NULL, every ``tenant_isolation`` policy
    evaluates to NULL, and NULL is a denial. The only readable table is
    ``tenant_branding``, whose SELECT policy is deliberately unconditional.
    ``test_the_public_branding_path_can_read_nothing_else`` proves the blast
    radius by querying every other table through this same posture.

    It is a normal pooled connection from the ordinary app engine: no second way
    to reach the database, and no superuser anywhere on an unauthenticated path.
    """
    session = get_sessionmaker(DbRole.APP)()
    try:
        session.begin()
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def load_branding_by_slug(session: Session, slug: str) -> Optional[TenantBranding]:
    """The storefront for a slug, or ``None``. Readable without a tenant."""
    return (
        session.query(TenantBranding)
        .filter(func.lower(TenantBranding.slug) == slug.strip().lower())
        .one_or_none()
    )


def load_branding_for_tenant(
    session: Session, tenant_id: UUID
) -> Optional[TenantBranding]:
    """The storefront of one tenant. Inside a bound session this is *the* row."""
    return session.get(TenantBranding, tenant_id)


# --------------------------------------------------------------------- schemas


class BrandingOut(BaseModel):
    """What a phone needs to draw a login screen. Public by design.

    Defined here rather than in ``branding.py`` because it is part of the login
    contract -- the app is handed its integrator's colours at authentication --
    and ``branding.py`` serves the same object over its public route.

    ``tenant_id`` is deliberately absent. The public path does not need it and
    an unauthenticated caller has no use for one.
    """

    model_config = ConfigDict(from_attributes=True)

    slug: str
    display_name: str
    logo_url: Optional[str] = None
    primary_color: str
    secondary_color: str
    support_email: Optional[str] = None
    support_phone: Optional[str] = None
    support_url: Optional[str] = None


class GrantOut(BaseModel):
    """A live role assignment as the API reports it."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    role: Role
    scope_type: ScopeType
    scope_id: Optional[UUID] = None
    valid_until: Optional[datetime] = None


class PrincipalOut(BaseModel):
    """The caller, as re-derived on this request. No credential of any kind."""

    user_id: UUID
    email: str
    display_name: str
    roles: List[Role]
    capabilities: List[Capability]
    grants: List[GrantOut]

    @classmethod
    def of(cls, principal: Principal) -> "PrincipalOut":
        return cls(
            user_id=principal.user_id,
            email=principal.email,
            display_name=principal.display_name,
            roles=sorted(principal.roles, key=lambda role: role.value),
            capabilities=sorted(
                principal.capabilities, key=lambda capability: capability.value
            ),
            grants=[GrantOut.model_validate(grant) for grant in principal.grants],
        )


class LoginRequest(BaseModel):
    """Slug, address, password. **No tenant id, and none is accepted.**

    ``extra="forbid"`` is the security control here: a body carrying
    ``tenant_id`` is refused with a 422 instead of quietly ignored, so the
    attempt shows up in a log rather than in nobody's mind.
    """

    model_config = ConfigDict(extra="forbid")

    slug: str = Field(min_length=2, max_length=64)
    email: str = Field(min_length=3, max_length=320, pattern=EMAIL_PATTERN)
    password: str = Field(min_length=1, max_length=1024)


class LoginResponse(BaseModel):
    """The one response body in this service that carries a credential.

    The token is minted here, has never been stored, expires, and is the only
    thing the caller can do anything with. No *stored* credential -- no password
    hash, no hub agent token -- appears in any response in this package.
    """

    token: str
    token_type: str = "bearer"
    expires_at: datetime
    principal: PrincipalOut
    branding: BrandingOut


# ---------------------------------------------------------------- dependencies

_bearer = HTTPBearer(auto_error=False, description="Session token from /v1/auth/login")


def _unauthenticated(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def current_principal(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
) -> Principal:
    """FastAPI dependency: the authenticated caller, or a 401.

    This is the only function in the service that produces a tenant id for a
    request, and it produces it from the signed token and nothing else. Every
    router depends on it -- directly, or through :func:`tenant_db`.

    The database is consulted on every call. That is one small query per request
    and it is what makes revocation and guest expiry immediate: the answer is
    computed from the rows that are visible *now*, not from what was true when
    the token was signed.
    """
    if credentials is None or not credentials.credentials:
        raise _unauthenticated("a bearer token is required")
    try:
        claims = read_token(credentials.credentials)
    except InvalidToken as exc:
        # One message for every failure mode. Which guess was closer is not
        # information an attacker is entitled to.
        _LOG.info("rejected a session token: %s", exc)
        raise _unauthenticated("invalid or expired session") from exc

    # The tenant for this transaction comes from the verified claim. Nothing the
    # client sent in a body, path or query is consulted -- here or anywhere.
    with tenant_session(claims.tenant_id) as session:
        principal = load_principal(session, claims.user_id)
    if principal is None:
        raise _unauthenticated("invalid or expired session")
    return principal


def tenant_db(
    principal: Principal = Depends(current_principal),
) -> Iterator[Session]:
    """FastAPI dependency: a session bound to the caller's tenant.

    Handlers that take this can be written with no tenant predicate at all,
    which is the point: there is no filter to forget, because the filter is a
    policy in PostgreSQL.
    """
    yield from open_tenant_session(principal.tenant_id)


@contextmanager
def tenant_admin_session(tenant_id: UUID) -> Iterator[Session]:
    """A ``veyviz_admin_app`` session on the *same* tenant. One use only.

    THE POSTGRESQL RULE THAT MAKES THIS NECESSARY
    ---------------------------------------------
    An ``UPDATE`` must leave behind a row that is still visible under the table's
    ``SELECT`` policies. PostgreSQL checks the *new* row against them, not only
    against the ``UPDATE`` policy's ``WITH CHECK``. A role therefore cannot write
    a row it would no longer be allowed to read.

    ``role_assignments_effective`` -- the SELECT policy that hides a grant whose
    window has closed -- makes that rule bite in exactly one place: setting
    ``revoked_at``. The moment that column stops being NULL the row fails
    ``veyviz_window_is_open``, so ``veyviz_app`` is refused with "new row
    violates row-level security policy", and it is refused *whatever* the UPDATE
    policy says. The comment in ``001_tenancy.sql`` that revocation was left
    possible by omitting the window from the amend policy's ``WITH CHECK`` is
    true and not sufficient; the SELECT policy gets there first.

    So closing a grant is done on the connection that is permitted to see closed
    grants. That is ``veyviz_admin_app``, and this is the whole reason it exists:
    ``000_roles.sql`` describes it as the login "allowed to see role assignments
    whose validity window has closed". Nothing else about it is more powerful --
    it is not a superuser, it does not bypass RLS, and its policy is keyed on the
    same ``veyviz.tenant_id`` GUC, so it cannot reach another integrator any more
    than the app role can. ``test_the_console_connection_is_no_less_isolated``
    asserts that rather than assuming it.

    The pattern at the call site is: read and authorise on the app connection, so
    the window and the tenant are enforced by the policy that hides an expired
    row, then write here. Reading through this session instead would mean the
    application, not the database, deciding whether a pass was still open.
    """
    with tenant_session(tenant_id, role=DbRole.ADMIN) as session:
        yield session


def requires(*capabilities: Capability) -> Callable[..., Principal]:
    """Dependency factory: refuse a caller lacking any of ``capabilities``.

    Returns 403 rather than 404, because by this point the caller *is*
    authenticated inside their own tenant; hiding the existence of an endpoint
    from one's own colleagues buys nothing and confuses support.
    """

    def _guard(principal: Principal = Depends(current_principal)) -> Principal:
        missing = [
            capability for capability in capabilities if not principal.has(capability)
        ]
        if missing:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "this role may not "
                    + ", ".join(capability.value for capability in missing)
                ),
            )
        return principal

    return _guard


# ------------------------------------------------------------------- the routes

router = APIRouter(prefix="/v1/auth", tags=["identity"])


def _token_horizon(
    principal: Principal, now: datetime, settings: AuthSettings
) -> datetime:
    """When the token being minted should die.

    The ordinary answer is ``now + ttl``. The interesting one is a caller whose
    every grant is time-limited -- a Guest -- in which case the token is cut back
    to the end of their last window. A guest pass that closes at 18:00 does not
    hand out a credential that is syntactically valid until midnight.

    This is a convenience, not the enforcement. Even a token that outlived its
    grants would be useless, because authority is re-derived per request and an
    expired grant is invisible to the read.
    """
    horizon = now + timedelta(seconds=settings.token_ttl_s)
    windows = [grant.valid_until for grant in principal.grants]
    if windows and all(window is not None for window in windows):
        latest = max(window for window in windows if window is not None)
        horizon = min(horizon, latest)
    return horizon


@router.post("/login", response_model=LoginResponse)
def login(payload: LoginRequest) -> LoginResponse:
    """Exchange integrator slug, address and password for a session.

    Three steps, in this order and for this reason:

    1. **Slug -> tenant**, through :func:`public_session`, which has no tenant
       context and can therefore read nothing but ``tenant_branding``. This is
       the only moment a client-supplied value selects a tenant, and it selects
       one only to *offer* an authentication attempt against it -- no data is
       readable until step 2 succeeds.
    2. **Address + password -> user**, inside a session already bound to that
       tenant, so the lookup cannot reach a person at another integrator even if
       the address is identical. Two integrators may both have an
       ``owner@example.com``; they are two people and two passwords.
    3. **User -> live grants.** Somebody with no open grant cannot sign in, which
       is how a guest whose weekend ended is refused at the front door as well as
       at every subsequent request.

    Failures in steps 1 to 3 return the same 401 with the same message. An
    endpoint that distinguished "no such integrator" from "no such person" from
    "wrong password" would be an enumeration tool with a login form attached.
    """
    settings = current_auth_settings()
    denied = _unauthenticated("invalid credentials")

    with public_session() as session:
        branding_row = load_branding_by_slug(session, payload.slug)
        if branding_row is None:
            _dummy_verify(payload.password)
            raise denied
        tenant_id = branding_row.tenant_id
        branding = BrandingOut.model_validate(branding_row)

    now = datetime.now(timezone.utc)
    with tenant_session(tenant_id) as session:
        user = (
            session.query(User)
            .filter(func.lower(User.email) == payload.email.strip().lower())
            .one_or_none()
        )
        if user is None or not user.is_active:
            _dummy_verify(payload.password)
            raise denied
        if not verify_password(payload.password, user.password_hash):
            raise denied
        principal = load_principal(session, user.id)
        if principal is None:
            raise denied
        user.last_login_at = now

    expires_at = _token_horizon(principal, now, settings)
    if expires_at <= now:
        # Every grant closed between the read and here. Vanishingly unlikely and
        # not a reason to hand out a token that is already dead.
        raise denied
    token = issue_token(
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        expires_at=expires_at,
        issued_at=now,
        settings=settings,
    )
    _LOG.info(
        "session issued for user %s of tenant %s until %s",
        principal.user_id,
        principal.tenant_id,
        expires_at.isoformat(),
    )
    return LoginResponse(
        token=token,
        expires_at=expires_at,
        principal=PrincipalOut.of(principal),
        branding=branding,
    )


@router.get("/me", response_model=PrincipalOut)
def whoami(principal: Principal = Depends(current_principal)) -> PrincipalOut:
    """Who the bearer of this token is **right now**.

    Not a cached copy of what the token said at login. Roles, capabilities and
    grants are read back through the policies on every call, so a pass that
    closed a minute ago produces a 401 here and a revoked one does too.
    """
    return PrincipalOut.of(principal)


class RoleCatalogueEntry(BaseModel):
    """One of the seven roles, and what holding it permits."""

    role: Role
    capabilities: List[Capability]
    may_grant: List[Role]


@router.get("/roles", response_model=List[RoleCatalogueEntry])
def roles(
    principal: Principal = Depends(requires(Capability.READ_PEOPLE)),
) -> List[RoleCatalogueEntry]:
    """The role model, so a console can render a grant form without hard-coding it."""
    return [
        RoleCatalogueEntry(
            role=role,
            capabilities=sorted(
                CAPABILITIES.get(role, frozenset()), key=lambda item: item.value
            ),
            may_grant=sorted(
                GRANTABLE_BY.get(role, frozenset()), key=lambda item: item.value
            ),
        )
        for role in Role
    ]
