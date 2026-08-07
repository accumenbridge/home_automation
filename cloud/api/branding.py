"""Per-tenant branding: the logo, the two colours and the number to ring.

WHY ONE OF THESE ROUTES HAS NO AUTHENTICATION
---------------------------------------------
A phone opening ``veyviz://acme`` has to draw Acme's logo, Acme's colours and
Acme's support number *before* anybody has typed a password. There is no
principal yet, so there is no tenant to take a context from, and inventing one
from the request would be precisely the mistake this service is built to prevent.

So ``GET /v1/branding/{slug}`` runs on :func:`cloud.api.auth.public_session`: an
ordinary ``veyviz_app`` connection with **no** tenant context set. What it can
read is decided by PostgreSQL and not by care taken in this file:
``veyviz_current_tenant()`` is NULL, every ``tenant_isolation`` policy evaluates
to NULL, NULL is a denial, and the single table with an unconditional SELECT
policy is ``tenant_branding``. The blast radius of this endpoint is therefore a
whole table that a reviewer can read in twenty seconds, rather than a
column-level exception hidden in a policy expression --
``test_the_public_branding_path_can_read_nothing_else`` queries every other table
through the same posture and asserts zero rows.

The alternative -- resolving a slug through a superuser connection on the
unauthenticated path -- trades a published logo for a code path that bypasses
every policy in the system. That is a far worse trade, and it is the one people
make by accident.

WHAT MAY LIVE HERE
------------------
Things an integrator prints on the side of a van. Nothing about a customer, a
site, a hub or a person. ``BrandingOut`` in ``auth.py`` enumerates the fields and
``test_the_public_response_carries_nothing_but_the_storefront`` fails if a later
change adds one, because a field added here is world-readable to anybody who can
guess a slug.

Writes are a different matter entirely and are tenant-scoped like everything
else: ``PATCH /v1/branding`` edits the caller's own row, identified by the tenant
in their verified token, and the ``branding_write_is_tenant_scoped`` policy
refuses anything else even if this file were wrong.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Path, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from cloud.api.auth import (
    UNPROCESSABLE,
    BrandingOut,
    Capability,
    Principal,
    current_principal,
    load_branding_by_slug,
    load_branding_for_tenant,
    public_session,
    requires,
    tenant_db,
)

_LOG = logging.getLogger("veyviz.cloud.api.branding")

__all__ = ["BrandingOut", "BrandingUpdate", "router"]

#: Same shapes the CHECK constraints in ``001_tenancy.sql`` enforce. Duplicated
#: here so a bad value is a readable 422 instead of a 500 carrying a constraint
#: name -- the database remains the thing that actually guarantees it.
SLUG_PATTERN = r"^[a-z0-9][a-z0-9-]{1,62}$"
HEX_COLOUR_PATTERN = r"^#[0-9a-fA-F]{6}$"


class BrandingUpdate(BaseModel):
    """Amend the caller's own storefront. Only the fields sent are applied.

    There is no ``tenant_id`` field and one may not be supplied: ``extra`` is
    forbidden, so a body carrying it is a 422. The row being edited is chosen by
    the caller's token, and by nothing else.

    Sending an explicit ``null`` clears an optional field; omitting it leaves the
    field alone. That distinction is why this is a PATCH rather than a PUT -- a
    PUT that treated "absent" as "clear" would wipe a support number every time a
    console saved a colour change.
    """

    model_config = ConfigDict(extra="forbid")

    slug: Optional[str] = Field(default=None, pattern=SLUG_PATTERN)
    display_name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    logo_url: Optional[str] = Field(default=None, max_length=2000)
    primary_color: Optional[str] = Field(default=None, pattern=HEX_COLOUR_PATTERN)
    secondary_color: Optional[str] = Field(default=None, pattern=HEX_COLOUR_PATTERN)
    support_email: Optional[str] = Field(default=None, max_length=320)
    support_phone: Optional[str] = Field(default=None, max_length=64)
    support_url: Optional[str] = Field(default=None, max_length=2000)


router = APIRouter(prefix="/v1/branding", tags=["branding"])


@router.get("/{slug}", response_model=BrandingOut)
def public_branding(
    slug: str = Path(min_length=2, max_length=64, description="The integrator's handle")
) -> BrandingOut:
    """The login screen for one integrator. **No authentication.**

    An unknown slug is a 404 with a message that says nothing about which
    integrators exist. That is thin cover -- a slug is printed on a van and is
    not a secret -- but there is no reason to make enumeration convenient.
    """
    with public_session() as session:
        row = load_branding_by_slug(session, slug)
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="no such integrator"
            )
        # Serialised inside the session: the ORM object is expired the moment the
        # transaction ends, and returning it would produce a lazy load with no
        # tenant context behind it.
        return BrandingOut.model_validate(row)


@router.get("", response_model=BrandingOut)
def own_branding(
    principal: Principal = Depends(current_principal),
    session: Session = Depends(tenant_db),
) -> BrandingOut:
    """The signed-in caller's own storefront.

    Available to every authenticated principal including a Guest: somebody let
    into a house for a weekend should see whose app they are holding and who to
    ring when the door does not open.
    """
    row = load_branding_for_tenant(session, principal.tenant_id)
    if row is None:  # pragma: no cover - provisioning always creates one
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="no branding for this tenant"
        )
    return BrandingOut.model_validate(row)


@router.patch("", response_model=BrandingOut)
def update_branding(
    payload: BrandingUpdate,
    principal: Principal = Depends(requires(Capability.MANAGE_BRANDING)),
    session: Session = Depends(tenant_db),
) -> BrandingOut:
    """Change the caller's own branding. TenantAdmin only.

    The row is fetched by ``principal.tenant_id`` -- the value the server signed
    -- and not by any identifier in the request. Two things then stand between a
    mistake here and one integrator editing another's storefront: the fetch
    returns nothing for a foreign tenant (the write policy is tenant-scoped even
    though the read policy is not), and the ``WITH CHECK`` clause would refuse
    the update anyway.

    A slug is globally unique because it is what an unauthenticated client
    presents; a collision is a 409 rather than a 500.
    """
    row = load_branding_for_tenant(session, principal.tenant_id)
    if row is None:  # pragma: no cover - provisioning always creates one
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="no branding for this tenant"
        )

    sent = payload.model_fields_set
    # Required columns are only assigned when a value actually arrived: sending
    # `"display_name": null` must not violate a NOT NULL at the database and
    # produce a 500 where a 422 belongs.
    for field in ("slug", "display_name", "primary_color", "secondary_color"):
        if field in sent:
            value = getattr(payload, field)
            if value is None:
                raise HTTPException(
                    status_code=UNPROCESSABLE,
                    detail=f"{field} may not be cleared",
                )
            setattr(row, field, value)
    for field in ("logo_url", "support_email", "support_phone", "support_url"):
        if field in sent:
            setattr(row, field, getattr(payload, field))

    row.updated_at = datetime.now(timezone.utc)
    try:
        session.flush()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="that slug already belongs to another integrator",
        ) from exc
    _LOG.info("branding updated for tenant %s by %s", principal.tenant_id, principal.user_id)
    return BrandingOut.model_validate(row)
