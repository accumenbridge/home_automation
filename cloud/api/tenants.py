"""The integrator, the people inside it, and the grants that let them in.

Every handler in this module takes :func:`cloud.api.auth.tenant_db`, which is a
session already bound to the caller's tenant by ``SET LOCAL veyviz.tenant_id``.
So the queries below carry no tenant predicate -- not because somebody trimmed
them, but because there is nothing for a tenant predicate to do. PostgreSQL is
applying it. Delete every ``.filter()`` in this file that mentions a tenant and
nothing changes, which is the property ``cloud/tests/test_tenancy_isolation.py``
asserts at the layer that enforces it.

The consequences are worth stating, because they are what a reviewer should be
checking for rather than reading each query:

* A ``user_id`` in a path that belongs to another integrator is **404**, not 403.
  The row is not hidden by a check in this file; it does not exist as far as this
  connection is concerned, so ``session.get`` returns ``None`` and the ordinary
  not-found path runs. There is no branch here that could be forgotten.
* An expired or revoked grant is **404** for the same reason: the
  ``role_assignments`` SELECT policy carries the window predicate, so a closed
  pass cannot be read, amended or re-opened by this service at all. Re-admitting
  a guest means issuing a new pass, which leaves an auditable row.
* A ``tenant_id`` in a request body is a **422**. Write schemas set
  ``extra="forbid"``: an unexpected field is refused loudly instead of ignored
  quietly, so the attempt is visible in a log.

WHO MAY HAND OUT WHAT
---------------------
Two independent questions, both asked on every grant:

1. *May this role issue that role at all?* -- :data:`cloud.api.auth.GRANTABLE_BY`.
   An Owner runs a household and may admit family, guests and a caretaker. Only
   a TenantAdmin may mint an Installer, a Technician or another TenantAdmin,
   because those three reach across the integrator's customers.
2. *Does the issuer's own scope contain the scope they are granting?* -- an Owner
   scoped to one account cannot issue a pass to a site in another account, even
   though the role itself is one they may hand out. That containment is computed
   from the hierarchy (:func:`_scope_contains`), and the hierarchy it walks is
   itself tenant-filtered, so the walk cannot leave the tenant.

There is no endpoint here that switches, dims, opens or unlocks anything.
Control does not traverse the cloud; this module carries identity.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, Final, FrozenSet, List, Optional
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from cloud.api.auth import (
    CAPABILITIES,
    EMAIL_PATTERN,
    GRANTABLE_BY,
    UNPROCESSABLE,
    Capability,
    GrantOut,
    Principal,
    hash_password,
    requires,
    tenant_admin_session,
    tenant_db,
)
from cloud.models import (
    Account,
    Hub,
    Role,
    RoleAssignment,
    ScopeType,
    Site,
    Tenant,
    User,
)

_LOG = logging.getLogger("veyviz.cloud.api.tenants")

__all__ = [
    "GrantCreate",
    "TenantOut",
    "TenantUpdate",
    "UserCreate",
    "UserOut",
    "UserUpdate",
    "router",
]

#: Roles that can administer the tenant itself. Derived from the capability
#: table rather than written out, so adding a second administrative role does
#: not silently leave the lock-out guard below checking the wrong thing.
ADMIN_ROLES: Final[FrozenSet[Role]] = frozenset(
    role
    for role, capabilities in CAPABILITIES.items()
    if Capability.MANAGE_TENANT in capabilities
)


# --------------------------------------------------------------------- schemas


class TenantOut(BaseModel):
    """The integrator this caller belongs to."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    is_active: bool
    created_at: datetime


class TenantUpdate(BaseModel):
    """Rename the integrator. Nothing else about a tenant is editable here."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)


class UserOut(BaseModel):
    """A person. **No ``password_hash`` field exists on this model.**

    Not "is excluded" -- does not exist. A stored credential that is absent from
    the response schema cannot be leaked by a later change to a query, and
    ``test_no_response_body_carries_a_stored_credential`` walks real responses to
    confirm it stays that way.
    """

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: str
    display_name: str
    phone: Optional[str] = None
    is_active: bool
    last_login_at: Optional[datetime] = None
    created_at: datetime
    #: Only the grants whose window is open. The policy decided that, not a
    #: filter in this file.
    grants: List[GrantOut] = Field(default_factory=list)


class UserCreate(BaseModel):
    """Create a person inside the caller's own tenant.

    There is no ``tenant_id`` here and adding one would be refused: the tenant is
    the caller's, taken from their verified token. ``password`` is optional --
    a person can exist before they have a way in, and a row with no
    ``password_hash`` cannot authenticate.
    """

    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=320, pattern=EMAIL_PATTERN)
    display_name: str = Field(min_length=1, max_length=200)
    phone: Optional[str] = Field(default=None, max_length=32)
    password: Optional[str] = Field(default=None, min_length=10, max_length=1024)


class UserUpdate(BaseModel):
    """Amend a person. Only the fields actually sent are applied."""

    model_config = ConfigDict(extra="forbid")

    display_name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    phone: Optional[str] = Field(default=None, max_length=32)
    is_active: Optional[bool] = None
    password: Optional[str] = Field(default=None, min_length=10, max_length=1024)


class GrantCreate(BaseModel):
    """Issue a role assignment.

    ``valid_until`` is optional for every role except ``guest``, where it is
    required twice over: once here, so the caller gets a readable 422, and once
    in the database, where ``role_assignments_guest_is_time_limited`` makes an
    unbounded guest pass unrepresentable no matter which code path tries.
    """

    model_config = ConfigDict(extra="forbid")

    role: Role
    scope_type: ScopeType = ScopeType.TENANT
    scope_id: Optional[UUID] = None
    valid_from: Optional[datetime] = None
    valid_until: Optional[datetime] = None
    note: Optional[str] = Field(default=None, max_length=500)


# ------------------------------------------------------------------- helpers


def _aware(moment: datetime) -> datetime:
    """Treat a naive timestamp as UTC.

    A client that sends ``2026-08-07T18:00:00`` means six in the evening, and
    comparing that against an aware ``now()`` would raise rather than answer.
    Assuming UTC is the only defensible reading of a timestamp with no offset.
    """
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def _visible_grants(session: Session, user_id: UUID) -> List[GrantOut]:
    """Live grants for one person, in issue order.

    No window predicate is written here. The ``role_assignments_effective``
    policy carries it, so this returns exactly the grants that are in force at
    the instant of the transaction.
    """
    rows = (
        session.query(RoleAssignment)
        .filter(RoleAssignment.user_id == user_id)
        .order_by(RoleAssignment.created_at)
        .all()
    )
    return [GrantOut.model_validate(row) for row in rows]


def _as_user_out(session: Session, user: User) -> UserOut:
    out = UserOut.model_validate(user)
    out.grants = _visible_grants(session, user.id)
    return out


def _scope_ancestry(
    session: Session, scope_type: ScopeType, scope_id: Optional[UUID]
) -> Optional[Dict[str, Any]]:
    """Resolve a scope to the chain above it, or ``None`` if it does not exist.

    "Does not exist" covers a scope belonging to another integrator, because the
    lookups below run inside the caller's tenant context and a foreign row is not
    returned. That is the whole cross-tenant check: there is no comparison of
    tenant ids in this function to get wrong.
    """
    if scope_type is ScopeType.TENANT:
        return {}
    if scope_id is None:  # pragma: no cover - the shape check runs first
        return None
    if scope_type is ScopeType.ACCOUNT:
        account = session.get(Account, scope_id)
        return None if account is None else {"account": account.id}
    if scope_type is ScopeType.SITE:
        site = session.get(Site, scope_id)
        if site is None:
            return None
        return {"account": site.account_id, "site": site.id}
    hub = session.get(Hub, scope_id)
    if hub is None:
        return None
    site = session.get(Site, hub.site_id)
    if site is None:  # pragma: no cover - the composite FK makes this impossible
        return None
    return {"account": site.account_id, "site": site.id, "hub": hub.id}


def _scope_contains(
    session: Session,
    outer_type: ScopeType,
    outer_id: Optional[UUID],
    inner_type: ScopeType,
    inner_id: Optional[UUID],
) -> bool:
    """Does a grant scoped to ``outer`` reach ``inner``?

    Tenant contains everything. An account contains its sites and their hubs. A
    site contains its hubs. A hub contains itself. Anything else is False,
    including the interesting one: a site-scoped Owner cannot issue an
    account-wide pass, because widening a scope upward is how a caretaker for one
    flat becomes a caretaker for the block.
    """
    if outer_type is ScopeType.TENANT:
        return True
    if inner_type is ScopeType.TENANT:
        return False
    ancestry = _scope_ancestry(session, inner_type, inner_id)
    if ancestry is None:
        return False
    if outer_type is ScopeType.ACCOUNT:
        return ancestry.get("account") == outer_id
    if outer_type is ScopeType.SITE:
        return ancestry.get("site") == outer_id
    return ancestry.get("hub") == outer_id


def _may_issue(
    session: Session,
    principal: Principal,
    role: Role,
    scope_type: ScopeType,
    scope_id: Optional[UUID],
) -> bool:
    """Both halves of the question, asked of the *same* grant.

    Checking them separately would be a hole: an Owner of account A and a
    Caretaker of site B would otherwise combine into "may issue a caretaker
    grant" plus "reaches site B" and mint a pass they hold no authority for.
    Authority to issue a role and reach over a scope has to come from one grant.
    """
    for grant in principal.grants_with(Capability.MANAGE_GRANTS):
        if role not in GRANTABLE_BY.get(grant.role, frozenset()):
            continue
        if _scope_contains(
            session, grant.scope_type, grant.scope_id, scope_type, scope_id
        ):
            return True
    return False


def _live_admin_count(
    session: Session,
    *,
    excluding_assignment: Optional[UUID] = None,
    excluding_user: Optional[UUID] = None,
) -> int:
    """How many people could still administer this tenant afterwards.

    A tenant that revokes its last administrator needs a superuser and a phone
    call to get back in, and :func:`cloud.db.platform_session` is deliberately
    not reachable from a request handler. So the two operations that could cause
    it -- revoking an admin grant and deactivating an admin -- ask this first.

    Only live grants are counted, because only live grants are visible: the
    policy has already excluded the expired ones.
    """
    query = (
        session.query(func.count(func.distinct(RoleAssignment.user_id)))
        .select_from(RoleAssignment)
        .join(User, User.id == RoleAssignment.user_id)
        .filter(RoleAssignment.role.in_(list(ADMIN_ROLES)))
        .filter(User.is_active.is_(True))
    )
    if excluding_assignment is not None:
        query = query.filter(RoleAssignment.id != excluding_assignment)
    if excluding_user is not None:
        query = query.filter(RoleAssignment.user_id != excluding_user)
    return int(query.scalar() or 0)


def _conflict(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


def _not_found(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail)


def _unprocessable(detail: str) -> HTTPException:
    return HTTPException(status_code=UNPROCESSABLE, detail=detail)


# -------------------------------------------------------------------- routes

router = APIRouter(prefix="/v1", tags=["tenancy"])


@router.get("/tenant", response_model=TenantOut)
def read_tenant(
    principal: Principal = Depends(requires(Capability.READ_TENANT)),
    session: Session = Depends(tenant_db),
) -> TenantOut:
    """The caller's own integrator.

    ``session.query(Tenant).one()`` -- singular, with no ``WHERE``. Inside a
    bound session the ``tenants`` table has exactly one visible row, and that is
    the policy speaking rather than an assumption made here.
    """
    tenant = session.query(Tenant).one_or_none()
    if tenant is None:  # pragma: no cover - a token for a deleted tenant
        raise _not_found("no such tenant")
    return TenantOut.model_validate(tenant)


@router.patch("/tenant", response_model=TenantOut)
def rename_tenant(
    payload: TenantUpdate,
    principal: Principal = Depends(requires(Capability.MANAGE_TENANT)),
    session: Session = Depends(tenant_db),
) -> TenantOut:
    """Rename the integrator. TenantAdmin only."""
    tenant = session.query(Tenant).one_or_none()
    if tenant is None:  # pragma: no cover
        raise _not_found("no such tenant")
    tenant.name = payload.name
    tenant.updated_at = datetime.now(timezone.utc)
    session.flush()
    return TenantOut.model_validate(tenant)


@router.get("/tenant/users", response_model=List[UserOut])
def list_users(
    principal: Principal = Depends(requires(Capability.READ_PEOPLE)),
    session: Session = Depends(tenant_db),
    include_inactive: bool = Query(
        default=False, description="Include people who have been deactivated."
    ),
) -> List[UserOut]:
    """Everyone in this tenant.

    The query is ``session.query(User)`` with no tenant filter at all. Two
    integrators' users live in the same table and this returns one integrator's.
    """
    query = session.query(User)
    if not include_inactive:
        query = query.filter(User.is_active.is_(True))
    users = query.order_by(func.lower(User.email)).all()
    return [_as_user_out(session, user) for user in users]


@router.post(
    "/tenant/users", response_model=UserOut, status_code=status.HTTP_201_CREATED
)
def create_user(
    payload: UserCreate,
    principal: Principal = Depends(requires(Capability.MANAGE_PEOPLE)),
    session: Session = Depends(tenant_db),
) -> UserOut:
    """Add a person to the caller's tenant.

    ``tenant_id`` is stamped from the principal. It is not read from the body and
    could not be: :class:`UserCreate` forbids unknown fields, so a request
    carrying one is refused before this function runs. And if it somehow were
    read, the ``WITH CHECK`` half of ``tenant_isolation`` would refuse the insert
    -- two independent layers, neither of which is a code review.
    """
    user = User(
        tenant_id=principal.tenant_id,
        email=payload.email.strip(),
        display_name=payload.display_name,
        phone=payload.phone,
        password_hash=hash_password(payload.password) if payload.password else None,
    )
    session.add(user)
    try:
        session.flush()
    except IntegrityError as exc:
        session.rollback()
        raise _conflict("that address already belongs to somebody here") from exc
    return _as_user_out(session, user)


@router.get("/tenant/users/{user_id}", response_model=UserOut)
def read_user(
    user_id: UUID,
    principal: Principal = Depends(requires(Capability.READ_PEOPLE)),
    session: Session = Depends(tenant_db),
) -> UserOut:
    """One person by id.

    An id belonging to another integrator lands on the same 404 as an id that was
    never issued -- not because this function compares tenants, but because
    ``session.get`` finds nothing to compare.
    """
    user = session.get(User, user_id)
    if user is None:
        raise _not_found("no such person")
    return _as_user_out(session, user)


@router.patch("/tenant/users/{user_id}", response_model=UserOut)
def update_user(
    user_id: UUID,
    payload: UserUpdate,
    principal: Principal = Depends(requires(Capability.MANAGE_PEOPLE)),
    session: Session = Depends(tenant_db),
) -> UserOut:
    """Amend a person: name, phone, password, or switch them off.

    Deactivating is the reversible half of removing somebody; their grants and
    history stay, and they stop being able to authenticate immediately, because
    :func:`cloud.api.auth.load_principal` refuses an inactive user on the very
    next request rather than at the next token expiry.
    """
    user = session.get(User, user_id)
    if user is None:
        raise _not_found("no such person")

    sent = payload.model_fields_set
    if "display_name" in sent and payload.display_name is not None:
        user.display_name = payload.display_name
    if "phone" in sent:
        user.phone = payload.phone
    if "password" in sent and payload.password is not None:
        user.password_hash = hash_password(payload.password)
    if "is_active" in sent and payload.is_active is not None:
        # Only a guard against removing the *last* administrator. A tenant that
        # never had one is not made worse by this edit, and refusing every
        # deactivation in that case would be a lock nobody could open either.
        if (
            not payload.is_active
            and _live_admin_count(session) > 0
            and _live_admin_count(session, excluding_user=user.id) == 0
        ):
            raise _conflict(
                "that would leave this tenant with nobody who can administer it"
            )
        user.is_active = payload.is_active
    user.updated_at = datetime.now(timezone.utc)
    session.flush()
    return _as_user_out(session, user)


@router.get("/tenant/grants", response_model=List[GrantOut])
def list_grants(
    principal: Principal = Depends(requires(Capability.READ_PEOPLE)),
    session: Session = Depends(tenant_db),
) -> List[GrantOut]:
    """Every grant currently in force in this tenant.

    "Currently in force" is not a clause in this query -- there is none. The
    policy hides an expired or revoked assignment from ``veyviz_app`` entirely,
    which is why the app role cannot render a history screen and the tenant-admin
    console (a different database login) can.
    """
    rows = session.query(RoleAssignment).order_by(RoleAssignment.created_at).all()
    return [GrantOut.model_validate(row) for row in rows]


@router.post(
    "/tenant/users/{user_id}/grants",
    response_model=GrantOut,
    status_code=status.HTTP_201_CREATED,
)
def issue_grant(
    user_id: UUID,
    payload: GrantCreate,
    principal: Principal = Depends(requires(Capability.MANAGE_GRANTS)),
    session: Session = Depends(tenant_db),
) -> GrantOut:
    """Give somebody a role, over a scope, for a window of time.

    The order of the checks matters. The person is resolved first, so a caller
    probing another integrator's user ids gets a 404 before any of their own
    authority is considered -- the answer for "not yours" and "never existed" is
    identical and cheap.
    """
    user = session.get(User, user_id)
    if user is None:
        raise _not_found("no such person")

    if (payload.scope_type is ScopeType.TENANT) != (payload.scope_id is None):
        raise _unprocessable(
            "a tenant-wide grant carries no scope_id; anything narrower needs one"
        )
    if payload.role is Role.GUEST and payload.valid_until is None:
        raise _unprocessable(
            "a guest pass must state when it closes; an open-ended guest is not a guest"
        )

    now = datetime.now(timezone.utc)
    valid_from = _aware(payload.valid_from) if payload.valid_from else now
    valid_until = _aware(payload.valid_until) if payload.valid_until else None
    if valid_until is not None and valid_until <= valid_from:
        raise _unprocessable("valid_until must be after valid_from")

    if payload.scope_type is not ScopeType.TENANT:
        if _scope_ancestry(session, payload.scope_type, payload.scope_id) is None:
            raise _not_found("no such scope")
    if not principal.may_grant(payload.role):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"this role may not issue a {payload.role.value} grant",
        )
    if not _may_issue(
        session, principal, payload.role, payload.scope_type, payload.scope_id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="that scope is outside the reach of your own grant",
        )

    assignment = RoleAssignment(
        # The id and created_at are generated here rather than by the database,
        # and that is load-bearing rather than a style choice. If they were left
        # to the server defaults, SQLAlchemy would append ``RETURNING id,
        # created_at`` -- and PostgreSQL applies SELECT policies to the rows an
        # INSERT returns. A pass pre-issued for next Tuesday is not visible under
        # ``role_assignments_effective`` yet, so the RETURNING would fail and the
        # perfectly legal insert would come back as "new row violates row-level
        # security policy". Generating both values means a plain INSERT, which is
        # checked only against ``role_assignments_issue`` -- the policy the
        # schema wrote for exactly this, deliberately permitting any window.
        id=uuid4(),
        created_at=now,
        tenant_id=principal.tenant_id,
        user_id=user.id,
        role=payload.role,
        scope_type=payload.scope_type,
        scope_id=payload.scope_id,
        valid_from=valid_from,
        valid_until=valid_until,
        granted_by=principal.user_id,
        note=payload.note,
    )
    session.add(assignment)
    session.flush()
    _LOG.info(
        "grant %s issued to user %s by %s until %s",
        payload.role.value,
        user.id,
        principal.user_id,
        valid_until.isoformat() if valid_until else "further notice",
    )
    return GrantOut.model_validate(assignment)


@router.delete("/tenant/grants/{grant_id}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_grant(
    grant_id: UUID,
    principal: Principal = Depends(requires(Capability.MANAGE_GRANTS)),
    session: Session = Depends(tenant_db),
) -> None:
    """End a grant now. The row stays; ``revoked_at`` is set.

    This is a DELETE in HTTP and an UPDATE in SQL, deliberately. The row is the
    evidence that somebody had access between two instants, and destroying it
    would destroy the answer to "who was in the house on Tuesday". The effect is
    immediate for the holder: their next request re-derives authority, the policy
    no longer returns this row, and they are refused -- with nothing scheduled.

    A grant that has already closed is a 404 here, because the app role cannot
    see it. Revoking twice is therefore not an error that changes anything.

    The write is issued on the console connection, and the reason is a rule of
    PostgreSQL rather than a permission of ours: an UPDATE must leave a row that
    is still visible under the table's SELECT policies, and setting
    ``revoked_at`` is precisely the edit that makes a grant invisible to
    ``veyviz_app``. See :func:`cloud.api.auth.tenant_admin_session`. Everything
    that *decides* whether this revocation may happen has already been settled
    above, on the app connection, under the policy that hides expired rows.
    """
    assignment = session.get(RoleAssignment, grant_id)
    if assignment is None:
        raise _not_found("no such grant")
    if not principal.may_grant(assignment.role):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"this role may not revoke a {assignment.role.value} grant",
        )
    if not _may_issue(
        session,
        principal,
        assignment.role,
        assignment.scope_type,
        assignment.scope_id,
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="that grant is outside the reach of your own",
        )
    if (
        assignment.role in ADMIN_ROLES
        and _live_admin_count(session, excluding_assignment=assignment.id) == 0
    ):
        raise _conflict("that would leave this tenant with nobody who can administer it")

    with tenant_admin_session(principal.tenant_id) as console:
        closed = console.execute(
            update(RoleAssignment)
            .where(RoleAssignment.id == grant_id)
            # Idempotent by construction: a second revocation of the same grant
            # matches nothing rather than moving the timestamp forward and
            # rewriting when access actually ended.
            .where(RoleAssignment.revoked_at.is_(None))
            .values(revoked_at=datetime.now(timezone.utc))
        ).rowcount
    if not closed:  # pragma: no cover - the read above already refused this
        raise _not_found("no such grant")
    _LOG.info("grant %s revoked by %s", grant_id, principal.user_id)
