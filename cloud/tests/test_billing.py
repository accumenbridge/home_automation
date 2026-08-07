"""Billing: an install fee charged once, a month charged once, cameras counted.

WHY THESE PARTICULAR TESTS
--------------------------
Billing bugs are not like other bugs. Nobody files a ticket about a rounding
error; they lose confidence in the invoice and then in the company that sent it.
So the tests here are the four ways this module could quietly take the wrong
amount of somebody's money:

* the install fee charged twice, by a cron that overlapped
  (``test_the_install_fee_is_charged_once_and_only_once``);
* a mid-month install billed for a whole month
  (``test_a_mid_month_install_is_pro_rated_by_whole_days``);
* a household billed a Business tier's per-camera rate
  (``test_a_home_plan_is_never_charged_per_camera``);
* a line whose numbers do not multiply out, so nobody can check it by hand
  (``test_every_line_multiplies_out_exactly``).

Every expected amount below is computed with ``Decimal`` and ``ROUND_HALF_UP`` --
a second, independent implementation of the arithmetic -- rather than by calling
the function under test and asserting it equals itself.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Callable, Iterator, List, Tuple

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine

from cloud import db as db_module
from cloud.api import auth as auth_module
from cloud.api import billing as billing_module
from cloud.api.auth import AuthSettings, configure_auth, issue_token
from cloud.api.billing import (
    BillingError,
    UnknownPlan,
    add_month,
    count_cameras,
    end_subscription,
    format_minor,
    issue_invoice,
    list_invoices,
    next_period,
    run_billing,
    subscribe,
    upsert_plan,
)
from cloud.models import Role, RoleAssignment, ScopeType, User
from cloud.tests.conftest import SeededTenant, TwoTenants  # noqa: F401  (typing)

BILLING_TABLES: Tuple[str, ...] = (
    "billing_plans",
    "billing_subscriptions",
    "invoices",
    "invoice_lines",
)

#: Rupees, in paise. A Business tier as an integrator would actually price it.
INSTALL_FEE = 2_500_000      # INR 25,000 to put the system in
MONTHLY = 150_000            # INR 1,500 a month
PER_CAMERA = 30_000          # INR 300 per camera beyond the two included
INCLUDED_CAMERAS = 2

#: A household. The number that makes a per-camera charge impossible is the zero.
HOME_MONTHLY = 60_000


def _half_up(numerator: int, denominator: int) -> int:
    """The expected arithmetic, computed a different way from the code under test."""
    return int(
        (Decimal(numerator) / Decimal(denominator)).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )


# ------------------------------------------------------------------ fixtures


@pytest.fixture()
def auth_settings() -> Iterator[AuthSettings]:
    previous = auth_module.current_auth_settings()
    settings = configure_auth(
        AuthSettings(secret=uuid.uuid4().bytes * 2, token_ttl_s=3600, pbkdf2_iterations=1000)
    )
    try:
        yield settings
    finally:
        configure_auth(previous)


@pytest.fixture()
def api(auth_settings: AuthSettings) -> FastAPI:
    application = FastAPI(title="veyviz-cloud-billing")
    application.include_router(auth_module.router)
    application.include_router(billing_module.router)
    return application


@pytest.fixture()
def client(api: FastAPI) -> Iterator[TestClient]:
    with TestClient(api) as test_client:
        yield test_client


@pytest.fixture()
def token_for(auth_settings: AuthSettings) -> Callable[..., str]:
    def _token(tenant: "SeededTenant", *, role: Role = Role.TENANT_ADMIN) -> str:
        with db_module.platform_session() as session:
            user = User(
                tenant_id=tenant.tenant_id,
                email=f"{role.value}-{uuid.uuid4().hex[:6]}@{tenant.slug}.example",
                display_name=f"{tenant.name} {role.value}",
            )
            session.add(user)
            session.flush()
            session.add(
                RoleAssignment(
                    tenant_id=tenant.tenant_id,
                    user_id=user.id,
                    role=role,
                    scope_type=ScopeType.TENANT,
                )
            )
            session.flush()
            user_id = user.id
        return issue_token(
            tenant_id=tenant.tenant_id,
            user_id=user_id,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )

    return _token


@pytest.fixture()
def add_cameras() -> Callable[..., None]:
    """Put ``n`` cameras on a tenant's hub, as an installer's survey would."""

    def _add(tenant: "SeededTenant", count: int, *, kind: str = "camera") -> None:
        with db_module.platform_session() as session:
            for index in range(count):
                session.execute(
                    text(
                        "INSERT INTO devices (tenant_id, hub_id, node_id, kind, name) "
                        "VALUES (:t, :h, :node, :kind, :name)"
                    ),
                    {
                        "t": tenant.tenant_id,
                        "h": tenant.hub_id,
                        "node": f"{kind}-{index:02d}",
                        "kind": kind,
                        "name": f"Camera {index}",
                    },
                )

    return _add


@pytest.fixture()
def business_plan(tenants: "TwoTenants") -> Callable[..., uuid.UUID]:
    """``business_plan(tenant)`` -> the Business tier, priced as above."""

    def _make(tenant: "SeededTenant") -> uuid.UUID:
        with db_module.tenant_session(tenant.tenant_id) as session:
            return upsert_plan(
                session,
                code="business",
                name="Veyviz Business",
                install_fee_minor=INSTALL_FEE,
                monthly_minor=MONTHLY,
                per_camera_monthly_minor=PER_CAMERA,
                included_cameras=INCLUDED_CAMERAS,
            )

    return _make


@pytest.fixture()
def home_plan(tenants: "TwoTenants") -> Callable[..., uuid.UUID]:
    """The household tier. No per-camera rate at all -- that is the whole point."""

    def _make(tenant: "SeededTenant") -> uuid.UUID:
        with db_module.tenant_session(tenant.tenant_id) as session:
            return upsert_plan(
                session,
                code="home",
                name="Veyviz Home",
                install_fee_minor=INSTALL_FEE,
                monthly_minor=HOME_MONTHLY,
            )

    return _make


# ============================================================== the install fee


def test_the_install_fee_is_charged_once_and_only_once(
    tenants: "TwoTenants", business_plan: Callable[..., uuid.UUID]
) -> None:
    """A biller that is run twice must not bill an installation twice.

    Cron jobs overlap; operators re-run after a timeout; a deploy restarts a
    worker mid-pass. The flag is flipped in the same transaction that writes the
    line, so "charged once" is a property of the database rather than of the
    scheduler behaving.
    """
    alpha = tenants.alpha
    business_plan(alpha)
    with db_module.tenant_session(alpha.tenant_id) as session:
        subscribe(
            session,
            account_id=alpha.account_id,
            plan_code="business",
            started_on=date(2026, 3, 1),
            billing_day=1,
        )

    with db_module.tenant_session(alpha.tenant_id) as session:
        first = run_billing(session, on=date(2026, 3, 1))
        assert len(first.issued) == 1
        kinds = [line.kind for line in first.issued[0].lines]
        assert kinds == ["install", "monthly"]
        assert first.issued[0].total_minor == INSTALL_FEE + MONTHLY

        # The same morning, again. Nothing new, and no second fee.
        again = run_billing(session, on=date(2026, 3, 1))
        assert again.issued == ()

        # Next month: the monthly charge alone.
        april = run_billing(session, on=date(2026, 4, 1))
        assert len(april.issued) == 1
        assert [line.kind for line in april.issued[0].lines] == ["monthly"]
        assert april.issued[0].total_minor == MONTHLY

        charged = session.execute(
            text(
                "SELECT count(*) FROM invoice_lines WHERE kind = 'install'"
            )
        ).scalar_one()
    assert charged == 1


# ================================================================== proration


def test_a_mid_month_install_is_pro_rated_by_whole_days(
    tenants: "TwoTenants", business_plan: Callable[..., uuid.UUID]
) -> None:
    """Installed on the 17th, billed from the 1st: the stub period is 15 days.

    Charging a whole month for a fortnight is the kind of overcharge a customer
    notices on the first invoice, which is the worst possible one to get wrong.
    The proration lands on the *unit price*, so the line still reads
    ``1 x 725.81`` and multiplies out exactly.
    """
    alpha = tenants.alpha
    business_plan(alpha)
    with db_module.tenant_session(alpha.tenant_id) as session:
        subscribe(
            session,
            account_id=alpha.account_id,
            plan_code="business",
            started_on=date(2026, 3, 17),
            billing_day=1,
        )
        run = run_billing(session, on=date(2026, 3, 31))

    assert len(run.issued) == 1
    invoice = run.issued[0]
    assert invoice.period_start == date(2026, 3, 17)
    assert invoice.period_end == date(2026, 4, 1)

    days = (date(2026, 4, 1) - date(2026, 3, 17)).days
    full = (date(2026, 4, 17) - date(2026, 3, 17)).days
    assert (days, full) == (15, 31)

    monthly = next(line for line in invoice.lines if line.kind == "monthly")
    assert monthly.unit_minor == _half_up(MONTHLY * days, full)
    assert monthly.amount_minor == monthly.unit_minor
    assert "15 of 31 days" in monthly.description
    assert invoice.total_minor == INSTALL_FEE + monthly.amount_minor

    # A whole month is not pro-rated, and says nothing about days.
    with db_module.tenant_session(alpha.tenant_id) as session:
        april = run_billing(session, on=date(2026, 4, 1)).issued[0]
    whole = next(line for line in april.lines if line.kind == "monthly")
    assert whole.unit_minor == MONTHLY
    assert "days)" not in whole.description


def test_rounding_is_half_up_rather_than_bankers(tenants: "TwoTenants") -> None:
    """``round(2.5)`` is 3 here, not 2.

    Python's built-in rounds half to even, so an invoice built with it would
    round 2.5 paise down half the time and up the other half -- reconcilable by
    nobody, and wrong in a way that is invisible until an accountant totals a
    year. The rule is written out in integers so it cannot drift.
    """
    half_up = billing_module._round_half_up
    assert half_up(5, 2) == 3
    assert half_up(7, 2) == 4
    assert half_up(1, 3) == 0
    assert half_up(2, 3) == 1
    assert half_up(-5, 2) == -3
    for numerator in range(0, 200):
        assert half_up(numerator, 7) == _half_up(numerator, 7)
    with pytest.raises(BillingError):
        half_up(1, 0)


# ================================================================ per camera


def test_a_business_plan_charges_per_camera_beyond_what_is_included(
    tenants: "TwoTenants",
    business_plan: Callable[..., uuid.UUID],
    add_cameras: Callable[..., None],
) -> None:
    """Five cameras, two included, three billed -- and the line says so.

    The quantity on the line is the number of cameras and the unit is the rate,
    so ``3 x 300.00 = 900.00`` is checkable by the person holding the invoice.
    """
    alpha = tenants.alpha
    business_plan(alpha)
    add_cameras(alpha, 5)
    with db_module.tenant_session(alpha.tenant_id) as session:
        assert count_cameras(session, alpha.account_id) == 5
        subscribe(
            session,
            account_id=alpha.account_id,
            plan_code="business",
            started_on=date(2026, 3, 1),
            billing_day=1,
        )
        invoice = run_billing(session, on=date(2026, 3, 1)).issued[0]

    cameras = next(line for line in invoice.lines if line.kind == "per_camera")
    assert cameras.quantity == 3.0
    assert cameras.unit_minor == PER_CAMERA
    assert cameras.amount_minor == 3 * PER_CAMERA
    assert "5 installed, 2 included" in cameras.description
    assert invoice.total_minor == INSTALL_FEE + MONTHLY + 3 * PER_CAMERA


def test_a_home_plan_is_never_charged_per_camera(
    tenants: "TwoTenants",
    home_plan: Callable[..., uuid.UUID],
    add_cameras: Callable[..., None],
) -> None:
    """A household with six cameras pays for none of them.

    Not because a branch checks the plan's name. The home plan has no per-camera
    rate, so there is no number for the line to multiply by and the line is never
    written -- the same code path Business uses, arriving at nothing.
    """
    alpha = tenants.alpha
    home_plan(alpha)
    add_cameras(alpha, 6)
    with db_module.tenant_session(alpha.tenant_id) as session:
        subscribe(
            session,
            account_id=alpha.account_id,
            plan_code="home",
            started_on=date(2026, 3, 1),
            billing_day=1,
        )
        invoice = run_billing(session, on=date(2026, 3, 1)).issued[0]

    assert [line.kind for line in invoice.lines] == ["install", "monthly"]
    assert invoice.total_minor == INSTALL_FEE + HOME_MONTHLY
    assert all("camera" not in line.description.lower() for line in invoice.lines)


def test_cameras_are_counted_from_the_inventory_not_from_a_number_somebody_typed(
    tenants: "TwoTenants",
    business_plan: Callable[..., uuid.UUID],
    add_cameras: Callable[..., None],
) -> None:
    """Decommissioned cameras stop being billed the month they come off the wall.

    Counting installed devices rather than a stored number is the honest default:
    a number somebody typed is wrong within a quarter, and it is wrong in the
    direction of over-billing, because nobody remembers to write it down when
    hardware is *removed*.
    """
    alpha = tenants.alpha
    business_plan(alpha)
    add_cameras(alpha, 4)
    with db_module.tenant_session(alpha.tenant_id) as session:
        subscribe(
            session,
            account_id=alpha.account_id,
            plan_code="business",
            started_on=date(2026, 3, 1),
            billing_day=1,
        )
        march = run_billing(session, on=date(2026, 3, 1)).issued[0]
    assert next(l for l in march.lines if l.kind == "per_camera").quantity == 2.0

    with db_module.platform_session() as session:
        session.execute(
            text(
                "UPDATE devices SET is_active = false "
                "WHERE node_id IN ('camera-02', 'camera-03')"
            )
        )
    with db_module.tenant_session(alpha.tenant_id) as session:
        assert count_cameras(session, alpha.account_id) == 2
        april = run_billing(session, on=date(2026, 4, 1)).issued[0]
    assert [line.kind for line in april.lines] == ["monthly"]


def test_an_agreed_camera_count_overrides_the_inventory(
    tenants: "TwoTenants",
    business_plan: Callable[..., uuid.UUID],
    add_cameras: Callable[..., None],
) -> None:
    """Contracts exist, so the override does too -- and it is on the row, auditably."""
    alpha = tenants.alpha
    business_plan(alpha)
    add_cameras(alpha, 9)
    with db_module.tenant_session(alpha.tenant_id) as session:
        subscribe(
            session,
            account_id=alpha.account_id,
            plan_code="business",
            started_on=date(2026, 3, 1),
            billing_day=1,
            camera_count_override=4,
            note="four cameras agreed in the contract regardless of installs",
        )
        invoice = run_billing(session, on=date(2026, 3, 1)).issued[0]
    cameras = next(line for line in invoice.lines if line.kind == "per_camera")
    assert cameras.quantity == 2.0  # four agreed, two included


# =============================================================== the arithmetic


def test_every_line_multiplies_out_exactly(
    tenants: "TwoTenants",
    business_plan: Callable[..., uuid.UUID],
    add_cameras: Callable[..., None],
) -> None:
    """``quantity x unit = amount`` on every line, and the lines sum to the total.

    An invoice a human cannot check with a calculator is an invoice that gets
    disputed, and the dispute costs more than the line. Asserted over a pro-rated
    period, which is the only place the arithmetic is interesting.
    """
    alpha = tenants.alpha
    business_plan(alpha)
    add_cameras(alpha, 5)
    with db_module.tenant_session(alpha.tenant_id) as session:
        subscribe(
            session,
            account_id=alpha.account_id,
            plan_code="business",
            started_on=date(2026, 3, 17),
            billing_day=1,
        )
        invoice = run_billing(session, on=date(2026, 3, 31)).issued[0]

    running = 0
    for line in invoice.lines:
        assert isinstance(line.unit_minor, int)
        assert isinstance(line.amount_minor, int)
        assert line.amount_minor == int(round(line.quantity)) * line.unit_minor, (
            f"line {line.position} ({line.kind}) does not multiply out: "
            f"{line.quantity} x {line.unit_minor} != {line.amount_minor}"
        )
        running += line.amount_minor
    assert running == invoice.total_minor
    assert format_minor(invoice.total_minor) == f"INR {invoice.total_minor // 100}." \
        f"{invoice.total_minor % 100:02d}"


def test_money_is_an_integer_all_the_way_down(platform_engine: Engine) -> None:
    """Every money column is ``bigint``. There is no float in the schema to find.

    A test about column types rather than about behaviour, because this is the
    property that cannot be recovered once it is lost: a ``double precision``
    column added later would pass every arithmetic test in this file while
    quietly corrupting totals at the fourth decimal place.
    """
    with platform_engine.connect() as connection:
        rows = connection.execute(
            text(
                """
                SELECT table_name, column_name, data_type
                  FROM information_schema.columns
                 WHERE table_schema = 'public'
                   AND (column_name LIKE '%_minor' OR column_name LIKE '%fee%')
                 ORDER BY table_name, column_name
                """
            )
        ).all()
    assert rows, "no money columns found -- did the migration run?"
    for table_name, column_name, data_type in rows:
        assert data_type in ("bigint", "boolean"), (
            f"{table_name}.{column_name} is {data_type}; money is a whole number "
            "of minor units and nothing else"
        )


# ============================================================== periods and runs


def test_periods_tile_the_calendar_with_no_gap_and_no_overlap() -> None:
    """The stub, then whole months from where it ended.

    An overlap bills somebody twice for the same week; a gap loses a month's
    revenue silently. Both come from computing each period from "today" instead
    of from the previous period's end, which is why :func:`next_period` takes the
    previous end and nothing else.
    """
    start, end = next_period(
        started_on=date(2026, 3, 17), billing_day=1, last_period_end=None
    )
    assert (start, end) == (date(2026, 3, 17), date(2026, 4, 1))

    previous_end = end
    for expected in (date(2026, 5, 1), date(2026, 6, 1), date(2026, 7, 1)):
        start, end = next_period(
            started_on=date(2026, 3, 17), billing_day=1, last_period_end=previous_end
        )
        assert start == previous_end, "a period must start where the last one ended"
        assert end == expected
        previous_end = end

    # December wraps the year rather than producing month 13.
    assert add_month(date(2026, 12, 15)) == date(2027, 1, 15)


def test_the_biller_catches_up_missed_months_without_overlapping(
    tenants: "TwoTenants", business_plan: Callable[..., uuid.UUID]
) -> None:
    """A biller that did not run for three months issues three invoices, in order.

    And they tile: each period starts exactly where the last one ended, so nobody
    is billed twice for February because the job was down.
    """
    alpha = tenants.alpha
    business_plan(alpha)
    with db_module.tenant_session(alpha.tenant_id) as session:
        subscribe(
            session,
            account_id=alpha.account_id,
            plan_code="business",
            started_on=date(2026, 1, 1),
            billing_day=1,
        )
        run_billing(session, on=date(2026, 1, 1))
        catch_up = run_billing(session, on=date(2026, 4, 1))

    assert [invoice.period_start for invoice in catch_up.issued] == [
        date(2026, 2, 1),
        date(2026, 3, 1),
        date(2026, 4, 1),
    ]
    with db_module.tenant_session(alpha.tenant_id) as session:
        every = sorted(list_invoices(session), key=lambda i: i.period_start)
    starts = [invoice.period_start for invoice in every]
    ends = [invoice.period_end for invoice in every]
    assert starts == [date(2026, m, 1) for m in (1, 2, 3, 4)]
    assert ends[:-1] == starts[1:], "periods must tile with no gap and no overlap"


def test_the_biller_stops_at_the_end_of_a_subscription(
    tenants: "TwoTenants", business_plan: Callable[..., uuid.UUID]
) -> None:
    """A customer who left in February is not invoiced in March."""
    alpha = tenants.alpha
    business_plan(alpha)
    with db_module.tenant_session(alpha.tenant_id) as session:
        subscription = subscribe(
            session,
            account_id=alpha.account_id,
            plan_code="business",
            started_on=date(2026, 1, 1),
            billing_day=1,
        )
        run_billing(session, on=date(2026, 1, 1))
        assert end_subscription(session, subscription, ended_on=date(2026, 2, 1)) is True
        assert end_subscription(session, subscription, ended_on=date(2026, 2, 1)) is False
        later = run_billing(session, on=date(2026, 5, 1))
    assert later.issued == ()


def test_an_account_cannot_hold_two_live_subscriptions(
    tenants: "TwoTenants",
    business_plan: Callable[..., uuid.UUID],
    home_plan: Callable[..., uuid.UUID],
) -> None:
    """Two would each invoice every month, and the customer would pay twice."""
    alpha = tenants.alpha
    business_plan(alpha)
    home_plan(alpha)
    with db_module.tenant_session(alpha.tenant_id) as session:
        subscribe(
            session,
            account_id=alpha.account_id,
            plan_code="business",
            started_on=date(2026, 1, 1),
        )
        with pytest.raises(BillingError, match="already has a live subscription"):
            subscribe(
                session,
                account_id=alpha.account_id,
                plan_code="home",
                started_on=date(2026, 2, 1),
            )
        with pytest.raises(UnknownPlan):
            subscribe(
                session,
                account_id=alpha.account_id,
                plan_code="platinum",
                started_on=date(2026, 2, 1),
            )


def test_a_period_that_runs_backwards_is_refused(
    tenants: "TwoTenants", business_plan: Callable[..., uuid.UUID]
) -> None:
    business_plan(tenants.alpha)
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        subscription = subscribe(
            session,
            account_id=tenants.alpha.account_id,
            plan_code="business",
            started_on=date(2026, 1, 1),
        )
        with pytest.raises(BillingError, match="must run forwards"):
            issue_invoice(
                session,
                subscription,
                period_start=date(2026, 3, 1),
                period_end=date(2026, 2, 1),
            )


# ================================================================= the surface


def test_the_billing_surface_is_the_integrators_and_not_a_households(
    tenants: "TwoTenants", token_for: Callable[..., str], client: TestClient
) -> None:
    """An Owner holds READ_TENANT, and RLS separates integrators, not customers.

    So an invoice list served to READ_TENANT would show one household the
    neighbour's bill. This is the reason every billing route asks for
    MANAGE_TENANT, and it is asserted rather than left in a comment.
    """
    admin = {"Authorization": f"Bearer {token_for(tenants.alpha)}"}
    owner = {"Authorization": f"Bearer {token_for(tenants.alpha, role=Role.OWNER)}"}

    created = client.post(
        "/v1/billing/plans",
        json={
            "code": "business",
            "name": "Veyviz Business",
            "install_fee_minor": INSTALL_FEE,
            "monthly_minor": MONTHLY,
            "per_camera_monthly_minor": PER_CAMERA,
            "included_cameras": INCLUDED_CAMERAS,
        },
        headers=admin,
    )
    assert created.status_code == 201, created.text

    for path in ("/v1/billing/plans", "/v1/billing/invoices", "/v1/billing/subscriptions"):
        assert client.get(path, headers=owner).status_code == 403, path
        assert client.get(path, headers=admin).status_code == 200, path

    subscribed = client.post(
        "/v1/billing/subscriptions",
        json={
            "account_id": str(tenants.alpha.account_id),
            "plan_code": "business",
            "started_on": "2026-03-01",
            "billing_day": 1,
        },
        headers=admin,
    )
    assert subscribed.status_code == 201, subscribed.text

    run = client.post("/v1/billing/run", json={"on": "2026-03-01"}, headers=admin)
    assert run.status_code == 200
    assert run.json()["issued"] == 1
    assert run.json()["total_minor"] == INSTALL_FEE + MONTHLY

    # Pressed twice, because somebody will.
    again = client.post("/v1/billing/run", json={"on": "2026-03-01"}, headers=admin)
    assert again.json()["issued"] == 0

    # A field the model does not know about is a 422, not a silently ignored key.
    assert (
        client.post(
            "/v1/billing/plans",
            json={"code": "x", "name": "X", "tenant_id": str(tenants.beta.tenant_id)},
            headers=admin,
        ).status_code
        == 422
    )


# ================================================================== isolation


def test_the_billing_tables_are_isolated_at_the_database(
    tenants: "TwoTenants",
    business_plan: Callable[..., uuid.UUID],
    raw_app_sql: Callable[..., List[tuple]],
    platform_engine: Engine,
) -> None:
    """One integrator's revenue is not readable by another, at the database.

    This is the table an integrator would most mind a competitor on the same
    cluster seeing: it is their price list and their book of business. Read with
    no predicate at all, through bare psycopg, as ``veyviz_app``.
    """
    for tenant in (tenants.alpha, tenants.beta):
        business_plan(tenant)
        with db_module.tenant_session(tenant.tenant_id) as session:
            subscribe(
                session,
                account_id=tenant.account_id,
                plan_code="business",
                started_on=date(2026, 3, 1),
                billing_day=1,
            )
            run_billing(session, on=date(2026, 3, 1))

    with platform_engine.connect() as connection:
        for table in BILLING_TABLES:
            assert (
                connection.execute(
                    text(f"SELECT count(DISTINCT tenant_id) FROM {table}")
                ).scalar_one()
                == 2
            ), f"{table} does not hold two integrators' rows"

    for table in BILLING_TABLES:
        rows_a = raw_app_sql(f"SELECT tenant_id FROM {table}", tenant=tenants.alpha.tenant_id)
        rows_b = raw_app_sql(f"SELECT tenant_id FROM {table}", tenant=tenants.beta.tenant_id)
        assert rows_a and rows_b
        assert {row[0] for row in rows_a} == {tenants.alpha.tenant_id}
        assert {row[0] for row in rows_b} == {tenants.beta.tenant_id}

    # An aggregate, which no application-side row filter could have touched: one
    # integrator cannot even learn how much the other billed.
    total = raw_app_sql(
        "SELECT coalesce(sum(total_minor), 0) FROM invoices", tenant=tenants.alpha.tenant_id
    )
    assert int(total[0][0]) == INSTALL_FEE + MONTHLY


def test_an_invoice_cannot_be_stamped_with_another_tenant(
    tenants: "TwoTenants", raw_sql_as: Callable[..., psycopg.Connection]
) -> None:
    """``WITH CHECK``: nobody plants a price list in somebody else's tenant."""
    connection = raw_sql_as("veyviz_app")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with connection.transaction():
            connection.execute(
                "SELECT set_config('veyviz.tenant_id', %s, true)",
                (str(tenants.alpha.tenant_id),),
            )
            connection.execute(
                "INSERT INTO billing_plans (tenant_id, code, name) "
                "VALUES (%s, 'planted', 'Planted')",
                (str(tenants.beta.tenant_id),),
            )
