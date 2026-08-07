"""Billing: an install fee, a monthly charge, and per-camera for Business.

MONEY IS AN INTEGER NUMBER OF MINOR UNITS
-----------------------------------------
Every amount in this module is a whole number of paise (or cents), held in a
``bigint``. There is no float anywhere in the path from a plan to an invoice
total, and there is no ``numeric`` that somebody will eventually divide. An
invoice that is off by one paisa is an invoice an accountant will not sign, and
floating point produces that for free at a rate of roughly one line in a few
thousand -- which is often enough to be a monthly support call and rare enough
that nobody finds it in testing.

Where a division is genuinely required -- a mid-month install, pro-rated -- it is
integer division with an explicit rounding rule (:func:`_round_half_up`), and the
result is written onto the invoice line as a *unit price* so that ``quantity x
unit = amount`` holds exactly on every line. An invoice a human cannot check with
a calculator is an invoice that gets disputed.

THREE CHARGES, AND WHY EACH IS SHAPED THE WAY IT IS
---------------------------------------------------
* **Install fee.** Once per subscription, on its first invoice. The flag that
  says it has been charged is flipped in the same transaction that writes the
  line, so a biller that is run twice -- an overlapping cron, an operator
  re-running after a timeout -- cannot charge it twice. That is a real failure and
  it is the kind a customer notices immediately.
* **Monthly recurring.** Charged for the period; pro-rated by whole days when the
  period is a stub, which happens exactly once per subscription (between the
  install and the first billing day) and never again.
* **Per camera, for Business.** A plan carries ``per_camera_monthly_minor`` and
  ``included_cameras``. A home plan carries zero, so a household *cannot* be
  charged per camera -- not because the code checks, but because there is no
  number to multiply by. ``test_a_home_plan_is_never_charged_per_camera``
  asserts it against the same code path Business uses.

The camera count comes from the device inventory unless the integrator agreed a
fixed number (``camera_count_override``). Counting what is installed is the
honest default; the override exists because contracts exist.

TENANCY, AND WHO MAY SEE AN INVOICE
-----------------------------------
Every route here needs ``MANAGE_TENANT``, which only a TenantAdmin holds -- and
that is a decision worth stating rather than an oversight. Row level security
isolates *integrators* from each other; it does not isolate one of an
integrator's customers from another, because the tenant boundary is the
integrator. An Owner holds ``READ_TENANT``, so an endpoint that listed invoices
to READ_TENANT would show one household its neighbour's bill. Customer-facing
billing is an account-scoped screen and it is not this surface.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Dict, Final, List, Optional, Tuple
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from cloud.api.auth import Capability, Principal, requires, tenant_db

_LOG = logging.getLogger("veyviz.cloud.billing")

__all__ = [
    "BillingError",
    "BillingRun",
    "CAMERA_KINDS",
    "InvoiceLine",
    "InvoiceRecord",
    "MAX_CATCHUP_PERIODS",
    "UnknownPlan",
    "UnknownSubscription",
    "add_month",
    "count_cameras",
    "end_subscription",
    "format_minor",
    "issue_invoice",
    "list_invoices",
    "list_plans",
    "list_subscriptions",
    "mark_paid",
    "next_period",
    "invoice_view",
    "router",
    "run_billing",
    "subscribe",
    "upsert_plan",
]

#: Device kinds that count as a camera for billing. Taken from the hub's own
#: manifest vocabulary. A kind this list does not know is not billed, which is
#: the safe direction: under-billing is an invoice somebody corrects, and
#: over-billing is a customer who no longer trusts the invoice.
CAMERA_KINDS: Final[Tuple[str, ...]] = ("camera", "doorbell", "cctv", "vision")

#: How many missed periods one :func:`run_billing` will catch up. A biller that
#: has not run for a year should produce a loud partial result and a log line,
#: not twelve invoices in one silent pass that nobody reviewed.
MAX_CATCHUP_PERIODS: Final[int] = 6

#: Line kinds the schema allows.
LINE_KINDS: Final[Tuple[str, ...]] = ("install", "monthly", "per_camera", "credit")


class BillingError(RuntimeError):
    """A billing operation was asked for something that does not add up."""


class UnknownPlan(LookupError):
    """No plan with that code in this tenant."""


class UnknownSubscription(LookupError):
    """No subscription with that id in this tenant."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------- money


def _round_half_up(numerator: int, denominator: int) -> int:
    """``round(numerator / denominator)``, half away from zero, in integers.

    ``floor(n/d + 1/2)`` is ``(2n + d) // (2d)``. Written this way rather than
    with ``round()`` because Python's ``round`` is banker's rounding -- ``round
    (0.5)`` is 0 -- and an invoice that rounds 2.5 paise down half the time and up
    the other half is one nobody can reconcile.
    """
    if denominator <= 0:
        raise BillingError("a rate cannot be divided by zero days")
    if numerator < 0:
        return -((-2 * numerator + denominator) // (2 * denominator))
    return (2 * numerator + denominator) // (2 * denominator)


def format_minor(minor: int, currency: str = "INR") -> str:
    """``123456`` -> ``'INR 1234.56'``. For a log line or a CLI, never for maths."""
    sign = "-" if minor < 0 else ""
    whole, part = divmod(abs(int(minor)), 100)
    return f"{sign}{currency} {whole}.{part:02d}"


# ---------------------------------------------------------------------- dates


def add_month(day: date) -> date:
    """The same day of the next month.

    Safe without clamping because ``billing_day`` is constrained to 1..28 by the
    schema, so "the 30th" cannot silently become "the 1st" in February and issue
    two invoices in one month for half the fleet.
    """
    if day.month == 12:
        return date(day.year + 1, 1, day.day)
    return date(day.year, day.month + 1, day.day)


def _next_billing_day_after(start: date, billing_day: int) -> date:
    """The first occurrence of ``billing_day`` strictly after ``start``.

    This is the end of the stub period a mid-month install produces: install on
    the 17th with a billing day of the 1st and the stub runs 17 March -> 1 April.
    """
    candidate = date(start.year, start.month, billing_day)
    if candidate > start:
        return candidate
    return add_month(candidate)


def next_period(
    *, started_on: date, billing_day: int, last_period_end: Optional[date]
) -> Tuple[date, date]:
    """The next period to invoice for one subscription.

    The first is the stub: from the install to the first billing day, which may
    be a few days or nearly a month. Every one after it is a whole month from the
    previous period's end, so the periods tile the calendar with no gap and no
    overlap -- and "no overlap" is what stops a customer being billed twice for
    the same week when somebody changes the billing day.
    """
    if last_period_end is None:
        return started_on, _next_billing_day_after(started_on, billing_day)
    return last_period_end, add_month(last_period_end)


# -------------------------------------------------------------------- records


@dataclass(frozen=True)
class InvoiceLine:
    """One line. ``quantity * unit_minor == amount_minor``, exactly, always."""

    position: int
    kind: str
    description: str
    quantity: float
    unit_minor: int
    amount_minor: int


@dataclass(frozen=True)
class InvoiceRecord:
    """One issued invoice and what it is made of."""

    id: UUID
    account_id: UUID
    subscription_id: UUID
    period_start: date
    period_end: date
    issued_on: date
    currency: str
    total_minor: int
    status: str
    created: bool = True
    lines: Tuple[InvoiceLine, ...] = ()

    @property
    def total(self) -> str:
        return format_minor(self.total_minor, self.currency)


@dataclass(frozen=True)
class BillingRun:
    """What one pass of the biller produced."""

    on: date
    issued: Tuple[InvoiceRecord, ...] = ()
    skipped: Tuple[UUID, ...] = ()

    @property
    def total_minor(self) -> int:
        return sum(invoice.total_minor for invoice in self.issued)


# ---------------------------------------------------------------------- plans


def upsert_plan(
    session: Session,
    *,
    code: str,
    name: str,
    install_fee_minor: int = 0,
    monthly_minor: int = 0,
    per_camera_monthly_minor: int = 0,
    included_cameras: int = 0,
    currency: str = "INR",
    now: Optional[datetime] = None,
) -> UUID:
    """Create or update one of this integrator's plans. Returns its id.

    ``per_camera_monthly_minor`` left at zero is what makes a plan a home plan:
    there is then no number for the per-camera line to multiply by, so the line
    is not written at all. That is the enforcement, and it is structural rather
    than a branch somebody could invert.
    """
    at = now or _utcnow()
    row = session.execute(
        text(
            """
            INSERT INTO billing_plans
                (tenant_id, code, name, currency, install_fee_minor, monthly_minor,
                 per_camera_monthly_minor, included_cameras, created_at, updated_at)
            VALUES
                (veyviz_current_tenant(), :code, :name, :currency, :install,
                 :monthly, :per_camera, :included, :at, :at)
            ON CONFLICT ON CONSTRAINT billing_plans_code_key DO UPDATE SET
                name = EXCLUDED.name,
                currency = EXCLUDED.currency,
                install_fee_minor = EXCLUDED.install_fee_minor,
                monthly_minor = EXCLUDED.monthly_minor,
                per_camera_monthly_minor = EXCLUDED.per_camera_monthly_minor,
                included_cameras = EXCLUDED.included_cameras,
                updated_at = EXCLUDED.updated_at
            RETURNING id
            """
        ),
        {
            "code": code,
            "name": name,
            "currency": currency,
            "install": int(install_fee_minor),
            "monthly": int(monthly_minor),
            "per_camera": int(per_camera_monthly_minor),
            "included": int(included_cameras),
            "at": at,
        },
    ).one()
    return row.id


def list_plans(session: Session) -> List[Dict[str, Any]]:
    """This tenant's plans. No tenant predicate; the policy applies it."""
    rows = session.execute(
        text(
            "SELECT id, code, name, currency, install_fee_minor, monthly_minor, "
            "per_camera_monthly_minor, included_cameras, is_active "
            "FROM billing_plans ORDER BY code"
        )
    ).all()
    return [dict(row._mapping) for row in rows]


# --------------------------------------------------------------- subscriptions


def subscribe(
    session: Session,
    *,
    account_id: UUID,
    plan_code: str,
    started_on: date,
    billing_day: int = 1,
    camera_count_override: Optional[int] = None,
    note: Optional[str] = None,
    now: Optional[datetime] = None,
) -> UUID:
    """Put a customer on a plan. Returns the subscription id.

    Raises:
        UnknownPlan: no such plan in this tenant.
        BillingError: the customer already has a live subscription. The partial
            unique index refuses it at the database, so this is the readable
            version of a constraint that was going to fire anyway -- two live
            subscriptions would each issue an invoice every month for one house.
    """
    at = now or _utcnow()
    plan = session.execute(
        text("SELECT id FROM billing_plans WHERE code = :code AND is_active"),
        {"code": plan_code},
    ).first()
    if plan is None:
        raise UnknownPlan(f"no active plan {plan_code!r} in this tenant")

    live = session.execute(
        text(
            "SELECT id FROM billing_subscriptions "
            "WHERE account_id = :account_id AND ended_on IS NULL"
        ),
        {"account_id": account_id},
    ).first()
    if live is not None:
        raise BillingError(
            f"account {account_id} already has a live subscription ({live.id}); "
            "end it before starting another"
        )

    row = session.execute(
        text(
            """
            INSERT INTO billing_subscriptions
                (tenant_id, account_id, plan_id, started_on, billing_day,
                 camera_count_override, note, created_at, updated_at)
            VALUES
                (veyviz_current_tenant(), :account_id, :plan_id, :started_on,
                 :billing_day, :cameras, :note, :at, :at)
            RETURNING id
            """
        ),
        {
            "account_id": account_id,
            "plan_id": plan.id,
            "started_on": started_on,
            "billing_day": int(billing_day),
            "cameras": camera_count_override,
            "note": note,
            "at": at,
        },
    ).one()
    return row.id


def end_subscription(
    session: Session,
    subscription_id: UUID,
    *,
    ended_on: date,
    now: Optional[datetime] = None,
) -> bool:
    """Close a subscription. Returns False if it was already closed."""
    result = session.execute(
        text(
            "UPDATE billing_subscriptions SET ended_on = :ended_on, updated_at = :at "
            "WHERE id = :id AND ended_on IS NULL"
        ),
        {"ended_on": ended_on, "at": now or _utcnow(), "id": subscription_id},
    )
    return result.rowcount > 0


def list_subscriptions(session: Session) -> List[Dict[str, Any]]:
    rows = session.execute(
        text(
            "SELECT s.id, s.account_id, a.name AS account_name, p.code AS plan_code, "
            "s.started_on, s.ended_on, s.billing_day, s.install_fee_invoiced, "
            "s.camera_count_override FROM billing_subscriptions s "
            "JOIN accounts a ON a.id = s.account_id "
            "JOIN billing_plans p ON p.id = s.plan_id "
            "ORDER BY a.name"
        )
    ).all()
    return [dict(row._mapping) for row in rows]


def count_cameras(session: Session, account_id: UUID) -> int:
    """How many cameras are installed at this customer's sites, right now.

    Counted from the device inventory rather than from a number somebody typed,
    because the number somebody typed is wrong within a quarter. Only active
    devices on active hubs count: a camera that was decommissioned is not one the
    customer is paying for next month.
    """
    return int(
        session.execute(
            text(
                """
                SELECT count(*)
                  FROM devices d
                  JOIN hubs h ON h.id = d.hub_id
                  JOIN sites s ON s.id = h.site_id
                 WHERE s.account_id = :account_id
                   AND d.is_active AND h.is_active
                   AND d.kind = ANY(CAST(:kinds AS text[]))
                """
            ),
            {"account_id": account_id, "kinds": list(CAMERA_KINDS)},
        ).scalar_one()
    )


# ------------------------------------------------------------------- invoicing


def issue_invoice(
    session: Session,
    subscription_id: UUID,
    *,
    period_start: date,
    period_end: date,
    issued_on: Optional[date] = None,
    now: Optional[datetime] = None,
) -> InvoiceRecord:
    """Issue one invoice for one period. **Idempotent on (subscription, period).**

    The unique constraint ``invoices_period_key`` is the idempotency, so a second
    call returns the invoice that already exists with ``created=False`` rather
    than writing a second one. That matters more than it looks: the biller is a
    cron job, cron jobs overlap, and the failure mode of a non-idempotent biller
    is a customer charged twice with no way to tell which run did it.

    Raises:
        UnknownSubscription: no such subscription in this tenant.
        BillingError: a period that does not run forwards.
    """
    at = now or _utcnow()
    if period_end <= period_start:
        raise BillingError(
            f"a billing period must run forwards; got {period_start} to {period_end}"
        )

    subscription = session.execute(
        text(
            "SELECT s.id, s.account_id, s.started_on, s.ended_on, s.billing_day, "
            "s.install_fee_invoiced, s.camera_count_override, p.currency, "
            "p.install_fee_minor, p.monthly_minor, p.per_camera_monthly_minor, "
            "p.included_cameras, p.name AS plan_name "
            "FROM billing_subscriptions s JOIN billing_plans p ON p.id = s.plan_id "
            "WHERE s.id = :id FOR UPDATE OF s"
        ),
        {"id": subscription_id},
    ).first()
    if subscription is None:
        raise UnknownSubscription(f"no subscription {subscription_id} in this tenant")

    existing = session.execute(
        text(
            "SELECT id FROM invoices WHERE subscription_id = :id "
            "AND period_start = :period_start"
        ),
        {"id": subscription_id, "period_start": period_start},
    ).first()
    if existing is not None:
        return invoice_view(session, existing.id, created=False)

    invoice_id: UUID = session.execute(
        text(
            """
            INSERT INTO invoices
                (tenant_id, account_id, subscription_id, period_start, period_end,
                 issued_on, currency, total_minor, status, created_at, updated_at)
            VALUES
                (veyviz_current_tenant(), :account_id, :subscription_id,
                 :period_start, :period_end, :issued_on, :currency, 0, 'issued',
                 :at, :at)
            RETURNING id
            """
        ),
        {
            "account_id": subscription.account_id,
            "subscription_id": subscription_id,
            "period_start": period_start,
            "period_end": period_end,
            "issued_on": issued_on or period_start,
            "currency": str(subscription.currency),
            "at": at,
        },
    ).one().id

    lines = _build_lines(
        session, subscription=subscription, period_start=period_start, period_end=period_end
    )
    total = 0
    for line in lines:
        total += line.amount_minor
        session.execute(
            text(
                """
                INSERT INTO invoice_lines
                    (tenant_id, invoice_id, position, kind, description, quantity,
                     unit_minor, amount_minor, created_at)
                VALUES
                    (veyviz_current_tenant(), :invoice_id, :position, :kind,
                     :description, :quantity, :unit_minor, :amount_minor, :at)
                """
            ),
            {
                "invoice_id": invoice_id,
                "position": line.position,
                "kind": line.kind,
                "description": line.description,
                "quantity": line.quantity,
                "unit_minor": line.unit_minor,
                "amount_minor": line.amount_minor,
                "at": at,
            },
        )

    session.execute(
        text("UPDATE invoices SET total_minor = :total, updated_at = :at WHERE id = :id"),
        {"total": total, "at": at, "id": invoice_id},
    )
    if any(line.kind == "install" for line in lines):
        # In the same transaction as the line. This is what makes "charged once"
        # true for a biller that is run twice rather than merely likely.
        session.execute(
            text(
                "UPDATE billing_subscriptions SET install_fee_invoiced = true, "
                "updated_at = :at WHERE id = :id"
            ),
            {"at": at, "id": subscription_id},
        )

    _LOG.info(
        "invoiced subscription %s for %s..%s: %s",
        subscription_id,
        period_start,
        period_end,
        format_minor(total, str(subscription.currency)),
    )
    return invoice_view(session, invoice_id, created=True)


def _build_lines(
    session: Session, *, subscription: Any, period_start: date, period_end: date
) -> List[InvoiceLine]:
    """The three charges, in the order they appear on the paper.

    A period that is not a whole month -- which happens exactly once, between the
    install and the first billing day -- is pro-rated by whole days against what
    a *full* month from the same start date would have been. The proration lands
    on the unit price rather than on the quantity, so ``quantity x unit = amount``
    stays exact on every line and the invoice can be checked by hand.
    """
    full_days = (add_month(period_start) - period_start).days
    days = (period_end - period_start).days
    partial = days != full_days
    span = f"{period_start.isoformat()} to {period_end.isoformat()}"
    fraction = f" ({days} of {full_days} days)" if partial else ""

    lines: List[InvoiceLine] = []

    install_fee = int(subscription.install_fee_minor)
    if install_fee > 0 and not bool(subscription.install_fee_invoiced):
        lines.append(
            InvoiceLine(
                position=len(lines) + 1,
                kind="install",
                description="Installation and commissioning",
                quantity=1.0,
                unit_minor=install_fee,
                amount_minor=install_fee,
            )
        )

    monthly = int(subscription.monthly_minor)
    if monthly > 0:
        unit = _round_half_up(monthly * days, full_days) if partial else monthly
        lines.append(
            InvoiceLine(
                position=len(lines) + 1,
                kind="monthly",
                description=f"{subscription.plan_name}, {span}{fraction}",
                quantity=1.0,
                unit_minor=unit,
                amount_minor=unit,
            )
        )

    per_camera = int(subscription.per_camera_monthly_minor)
    if per_camera > 0:
        # A home plan never reaches this branch, because there is no rate. That
        # is the structural half of "per-camera is a Business line": not a check
        # on the plan's name, but the absence of a number to multiply by.
        counted = (
            int(subscription.camera_count_override)
            if subscription.camera_count_override is not None
            else count_cameras(session, subscription.account_id)
        )
        chargeable = max(0, counted - int(subscription.included_cameras))
        if chargeable > 0:
            unit = _round_half_up(per_camera * days, full_days) if partial else per_camera
            included = int(subscription.included_cameras)
            detail = f" ({counted} installed, {included} included)" if included else ""
            lines.append(
                InvoiceLine(
                    position=len(lines) + 1,
                    kind="per_camera",
                    description=f"Camera monitoring{detail}{fraction}",
                    quantity=float(chargeable),
                    unit_minor=unit,
                    amount_minor=chargeable * unit,
                )
            )

    return lines


def run_billing(
    session: Session,
    *,
    on: date,
    now: Optional[datetime] = None,
) -> BillingRun:
    """Invoice every subscription that is due on or before ``on``.

    Catches up: a biller that did not run for two months issues both periods,
    bounded by :data:`MAX_CATCHUP_PERIODS` so that a service which has been down
    for a year produces a loud partial result rather than twelve invoices in one
    unreviewed pass.

    Idempotent, because :func:`issue_invoice` is. Running it twice in one morning
    produces the same invoices and the same totals.
    """
    subscriptions = session.execute(
        text(
            "SELECT s.id, s.started_on, s.ended_on, s.billing_day "
            "FROM billing_subscriptions s "
            "WHERE s.started_on <= :on AND (s.ended_on IS NULL OR s.ended_on > s.started_on) "
            "ORDER BY s.created_at"
        ),
        {"on": on},
    ).all()

    issued: List[InvoiceRecord] = []
    skipped: List[UUID] = []
    for subscription in subscriptions:
        last_end: Optional[date] = session.execute(
            text(
                "SELECT max(period_end) FROM invoices WHERE subscription_id = :id"
            ),
            {"id": subscription.id},
        ).scalar()
        produced = 0
        while produced < MAX_CATCHUP_PERIODS:
            period_start, period_end = next_period(
                started_on=subscription.started_on,
                billing_day=int(subscription.billing_day),
                last_period_end=last_end,
            )
            if period_start > on:
                break
            if subscription.ended_on is not None and period_start >= subscription.ended_on:
                break
            record = issue_invoice(
                session,
                subscription.id,
                period_start=period_start,
                period_end=period_end,
                issued_on=on,
                now=now,
            )
            if record.created:
                issued.append(record)
            last_end = period_end
            produced += 1
        else:
            _LOG.error(
                "subscription %s is more than %d periods behind; billing it stopped "
                "at %s and a human should look at it",
                subscription.id,
                MAX_CATCHUP_PERIODS,
                last_end,
            )
            skipped.append(subscription.id)

    return BillingRun(on=on, issued=tuple(issued), skipped=tuple(skipped))


def mark_paid(
    session: Session, invoice_id: UUID, *, at: Optional[datetime] = None
) -> bool:
    """Record a payment. Returns False when the invoice was already paid or void."""
    result = session.execute(
        text(
            "UPDATE invoices SET status = 'paid', paid_at = :at, updated_at = :at "
            "WHERE id = :id AND status = 'issued'"
        ),
        {"at": at or _utcnow(), "id": invoice_id},
    )
    return result.rowcount > 0


# --------------------------------------------------------------------- reading


def invoice_view(
    session: Session, invoice_id: UUID, *, created: bool = False
) -> InvoiceRecord:
    """One invoice and its lines, in order."""
    head = session.execute(
        text(
            "SELECT id, account_id, subscription_id, period_start, period_end, "
            "issued_on, currency, total_minor, status FROM invoices WHERE id = :id"
        ),
        {"id": invoice_id},
    ).first()
    if head is None:
        raise UnknownSubscription(f"no invoice {invoice_id} in this tenant")
    lines = session.execute(
        text(
            "SELECT position, kind, description, quantity, unit_minor, amount_minor "
            "FROM invoice_lines WHERE invoice_id = :id ORDER BY position"
        ),
        {"id": invoice_id},
    ).all()
    return InvoiceRecord(
        id=head.id,
        account_id=head.account_id,
        subscription_id=head.subscription_id,
        period_start=head.period_start,
        period_end=head.period_end,
        issued_on=head.issued_on,
        currency=str(head.currency),
        total_minor=int(head.total_minor),
        status=str(head.status),
        created=created,
        lines=tuple(
            InvoiceLine(
                position=int(row.position),
                kind=str(row.kind),
                description=str(row.description),
                quantity=float(row.quantity),
                unit_minor=int(row.unit_minor),
                amount_minor=int(row.amount_minor),
            )
            for row in lines
        ),
    )


def list_invoices(
    session: Session, *, account_id: Optional[UUID] = None, limit: int = 100
) -> List[InvoiceRecord]:
    """This tenant's invoices, newest period first."""
    rows = session.execute(
        text(
            "SELECT id FROM invoices "
            "WHERE (CAST(:account_id AS uuid) IS NULL "
            "       OR account_id = CAST(:account_id AS uuid)) "
            "ORDER BY period_start DESC, created_at DESC LIMIT :limit"
        ),
        {"account_id": account_id, "limit": max(1, min(limit, 500))},
    ).all()
    return [invoice_view(session, row.id) for row in rows]


# -------------------------------------------------------------------- the API


class PlanIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    name: str
    install_fee_minor: int = 0
    monthly_minor: int = 0
    per_camera_monthly_minor: int = 0
    included_cameras: int = 0
    currency: str = "INR"


class PlanOut(BaseModel):
    id: UUID
    code: str
    name: str
    currency: str
    install_fee_minor: int
    monthly_minor: int
    per_camera_monthly_minor: int
    included_cameras: int
    is_active: bool


class SubscriptionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: UUID
    plan_code: str
    started_on: date
    billing_day: int = 1
    camera_count_override: Optional[int] = None
    note: Optional[str] = None


class SubscriptionOut(BaseModel):
    id: UUID
    account_id: UUID
    account_name: str
    plan_code: str
    started_on: date
    ended_on: Optional[date] = None
    billing_day: int
    install_fee_invoiced: bool
    camera_count_override: Optional[int] = None


class LineOut(BaseModel):
    position: int
    kind: str
    description: str
    quantity: float
    unit_minor: int
    amount_minor: int


class InvoiceOut(BaseModel):
    id: UUID
    account_id: UUID
    subscription_id: UUID
    period_start: date
    period_end: date
    issued_on: date
    currency: str
    total_minor: int
    status: str
    lines: List[LineOut] = Field(default_factory=list)


class RunIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    on: date


class RunOut(BaseModel):
    on: date
    issued: int
    total_minor: int
    invoices: List[InvoiceOut] = Field(default_factory=list)
    skipped: List[UUID] = Field(default_factory=list)


router = APIRouter(prefix="/v1/billing", tags=["billing"])


def _invoice_out(record: InvoiceRecord) -> InvoiceOut:
    return InvoiceOut(
        id=record.id,
        account_id=record.account_id,
        subscription_id=record.subscription_id,
        period_start=record.period_start,
        period_end=record.period_end,
        issued_on=record.issued_on,
        currency=record.currency,
        total_minor=record.total_minor,
        status=record.status,
        lines=[LineOut(**vars(line)) for line in record.lines],
    )


@router.get("/plans", response_model=List[PlanOut])
def read_plans(
    principal: Principal = Depends(requires(Capability.MANAGE_TENANT)),
    session: Session = Depends(tenant_db),
) -> List[PlanOut]:
    return [PlanOut(**row) for row in list_plans(session)]


@router.post("/plans", response_model=PlanOut, status_code=status.HTTP_201_CREATED)
def create_plan(
    body: PlanIn,
    principal: Principal = Depends(requires(Capability.MANAGE_TENANT)),
    session: Session = Depends(tenant_db),
) -> PlanOut:
    plan_id = upsert_plan(
        session,
        code=body.code,
        name=body.name,
        install_fee_minor=body.install_fee_minor,
        monthly_minor=body.monthly_minor,
        per_camera_monthly_minor=body.per_camera_monthly_minor,
        included_cameras=body.included_cameras,
        currency=body.currency,
    )
    row = next(item for item in list_plans(session) if item["id"] == plan_id)
    return PlanOut(**row)


@router.get("/subscriptions", response_model=List[SubscriptionOut])
def read_subscriptions(
    principal: Principal = Depends(requires(Capability.MANAGE_TENANT)),
    session: Session = Depends(tenant_db),
) -> List[SubscriptionOut]:
    return [SubscriptionOut(**row) for row in list_subscriptions(session)]


@router.post(
    "/subscriptions", response_model=SubscriptionOut, status_code=status.HTTP_201_CREATED
)
def create_subscription(
    body: SubscriptionIn,
    principal: Principal = Depends(requires(Capability.MANAGE_TENANT)),
    session: Session = Depends(tenant_db),
) -> SubscriptionOut:
    try:
        subscription_id = subscribe(
            session,
            account_id=body.account_id,
            plan_code=body.plan_code,
            started_on=body.started_on,
            billing_day=body.billing_day,
            camera_count_override=body.camera_count_override,
            note=body.note,
        )
    except UnknownPlan as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except BillingError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    row = next(
        item for item in list_subscriptions(session) if item["id"] == subscription_id
    )
    return SubscriptionOut(**row)


@router.get("/invoices", response_model=List[InvoiceOut])
def read_invoices(
    account_id: Optional[UUID] = None,
    limit: int = 100,
    principal: Principal = Depends(requires(Capability.MANAGE_TENANT)),
    session: Session = Depends(tenant_db),
) -> List[InvoiceOut]:
    """Every invoice this integrator has issued.

    ``MANAGE_TENANT`` rather than ``READ_TENANT``: see the module docstring. RLS
    separates integrators, not one integrator's customers from another's, and an
    Owner holds READ_TENANT.
    """
    return [
        _invoice_out(record)
        for record in list_invoices(session, account_id=account_id, limit=limit)
    ]


@router.get("/invoices/{invoice_id}", response_model=InvoiceOut)
def read_invoice(
    invoice_id: UUID,
    principal: Principal = Depends(requires(Capability.MANAGE_TENANT)),
    session: Session = Depends(tenant_db),
) -> InvoiceOut:
    try:
        return _invoice_out(invoice_view(session, invoice_id))
    except UnknownSubscription as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="no such invoice"
        ) from exc


@router.post("/run", response_model=RunOut)
def post_run(
    body: RunIn,
    principal: Principal = Depends(requires(Capability.MANAGE_TENANT)),
    session: Session = Depends(tenant_db),
) -> RunOut:
    """Run the biller for this integrator. Idempotent; safe to press twice."""
    run = run_billing(session, on=body.on)
    return RunOut(
        on=run.on,
        issued=len(run.issued),
        total_minor=run.total_minor,
        invoices=[_invoice_out(record) for record in run.issued],
        skipped=list(run.skipped),
    )
