"""KSEB LT-1A domestic tariff: slab arithmetic, projection and the cliff warning.

See ``docs/kseb-tariff.md``. That document grades every figure A/B/C by evidence
quality and this module is written to respect the grading rather than to look
complete:

* **Grade A** -- the *structure*. Telescopic to 250 units, then non-telescopic,
  where a single rate reaches back over *every* unit including the first fifty.
  Implemented directly, and :func:`energy_charge` has no
  ``250 * telescopic + excess * higher_rate`` term anywhere in it, because that
  is the intuitive formulation and it understates the cliff by ~17.7x.
* **Grade B** -- the rupee figures. Implemented, but behind a dated, versioned
  :class:`TariffOrder` carrying ``verified_against_gazette=False``, so a
  correction is a one-object change and nothing downstream can pretend the
  numbers are confirmed.
* **Grade C** -- the fixed charges and the fuel surcharge. Sources are
  irreconcilable, so they are :data:`None`. A :class:`Bill` with a ``None``
  component reports it in :attr:`Bill.omissions` and refuses to add it into a
  total. Substituting a plausible-looking ₹65 onto a customer's bill projection
  would be a confidently wrong rupee figure, which ``docs/kseb-tariff.md`` §0
  names as this product's single most dangerous failure mode.

Two things from the research shape the design more than anything else:

1. **250 is not the only cliff.** Every band edge is a discontinuity because the
   new rate is retroactive, and the 500-unit edge is the steepest single unit in
   the entire domestic tariff -- ₹484.20 of energy charge against ₹261.75 at
   250. :func:`next_boundary` therefore computes the edges from the order; no
   caller may hardcode 250. A bi-monthly consumer's first edge is 500, not 250,
   and half the customers who most need this warning are bi-monthly.
2. **An early-cycle projection is noise.** Extrapolating day 7 of a 60-day cycle
   multiplies the sampling error by roughly the cycle-to-elapsed ratio.
   :class:`Projection` therefore carries a :class:`~veyviz_agent.types.Confidence`
   and an interval, and :class:`TariffModule` warns only when the interval's
   *lower* bound clears the boundary and enough of the cycle has elapsed to
   mean anything. A gauge that fires every cycle is a gauge that gets swiped
   away along with the leak alert behind it.

This module never actuates. It raises a FINANCIAL alert and stops -- deciding on
a family's behalf that a cooler bedroom is worth less than ₹262 is not a
decision a tariff engine is entitled to make.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from enum import Enum
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from veyviz_agent.types import Alert, AlertTier, Confidence

__all__ = [
    "D",
    "Phase",
    "CycleType",
    "TariffConfigurationError",
    "TelescopicSlab",
    "NonTelescopicBand",
    "TariffOrder",
    "ToDWindow",
    "ToDSchedule",
    "KSERC_2024_12_05__STEP1",
    "KSERC_2024_12_05__STEP2",
    "CURRENT_ORDER",
    "LEGACY_TOD",
    "Bill",
    "Projection",
    "rupees",
    "cycle_days_for",
    "telescopic_limit",
    "is_telescopic",
    "band_for",
    "band_rate",
    "energy_charge",
    "duty",
    "fixed_charge",
    "fuel_surcharge",
    "effective_rate",
    "bill",
    "boundaries",
    "next_boundary",
    "crossing_cost",
    "crossing_cost_with_duty",
    "tod_applies",
    "tod_energy_charge",
    "project",
    "TariffModule",
    "SLAB_WARNING",
    "DEFAULT_ENERGY_ENTITY",
    "MIN_ELAPSED_FRACTION",
    "DEFAULT_Z",
    "DEFAULT_HALF_LIFE_DAYS",
    "MIN_DAILY_CV",
    "DEFAULT_TICK_S",
]

D = Decimal

#: Two decimal places, half-up, the way a bill is printed.
_PAISE = Decimal("0.01")

#: The alert type the ``slab_crossing_warning`` scenario matches on. Named here
#: rather than spelled inline so a rename cannot silently make the scenario's
#: assertions vacuous.
SLAB_WARNING = "slab_warning"

#: Main incomer CT on the reference house's DB module, in kWh. The hub may only
#: read what arrives over the API, and this is the entity that carries the
#: quantity KSEB bills.
DEFAULT_ENERGY_ENTITY = "db.meter_a_energy"

#: How much of the cycle must have elapsed before a projection is allowed to
#: speak at all. A quarter of a 30-day cycle is day 7.5; of a 60-day cycle,
#: day 15. Below this the point estimate is dominated by which days happened to
#: fall first, and the scenario's day-two silence is this constant.
MIN_ELAPSED_FRACTION = 0.25

#: Interval half-width in standard deviations. One sigma: this gates a warning,
#: not a payout, and being silent about a real cliff also has a cost.
DEFAULT_Z = 1.0

#: Recency weighting for the daily rate. Kerala's pre-monsoon peak decays into
#: the monsoon inside a single bi-monthly window, so a flat cycle mean
#: over-projects; a one-week half-life follows the trend without chasing a
#: single hot Sunday.
DEFAULT_HALF_LIFE_DAYS = 7.0

#: Floor on the day-to-day coefficient of variation. Three identical days are
#: evidence of a regular household, not of a household with no variance, and a
#: zero-width interval would warn on day three.
MIN_DAILY_CV = 0.15

#: How often the module re-projects. Ten minutes: the meter publishes every ten
#: seconds, and nothing about a month-end projection improves by recomputing it
#: at that rate.
DEFAULT_TICK_S = 600.0

#: Nominal cycle lengths. Real cycles drift -- KSEB's reading dates are not a
#: calendar -- so ``cycle_days`` is configurable and these are only defaults.
NOMINAL_CYCLE_DAYS: Dict[str, float] = {"monthly": 30.0, "bi_monthly": 60.0}


class TariffConfigurationError(ValueError):
    """A tariff order or site configuration that cannot be billed from.

    Raised at construction, not at billing time: a malformed slab table
    discovered halfway through a month is a wrong number on a customer's
    screen, and there is no safe way to guess what was meant.
    """


class Phase(Enum):
    """Connection phase. Changes the fixed charge and meter rent, never the slabs."""

    SINGLE = 1
    THREE = 3


class CycleType(Enum):
    """Billing cycle. The value doubles as the slab-boundary scaling factor.

    A bi-monthly consumer's telescopic limit is 500 units, not 250. Rendering a
    fixed 250 to them is wrong by a factor of two, and their stake at the cliff
    is double.
    """

    MONTHLY = 1
    BI_MONTHLY = 2

    @classmethod
    def parse(cls, value: Any) -> "CycleType":
        """Accept ``"monthly"``, ``"bi_monthly"``, ``1``, ``2`` or an instance."""
        if isinstance(value, cls):
            return value
        if isinstance(value, int) and not isinstance(value, bool):
            for member in cls:
                if member.value == value:
                    return member
            raise TariffConfigurationError(f"no billing cycle with value {value!r}")
        text = str(value).strip().lower().replace("-", "_").replace(" ", "_")
        if text in ("monthly", "month"):
            return cls.MONTHLY
        if text in ("bi_monthly", "bimonthly", "two_monthly", "bi"):
            return cls.BI_MONTHLY
        raise TariffConfigurationError(
            f"unknown billing cycle {value!r}; expected 'monthly' or 'bi_monthly'"
        )


def rupees(amount: Decimal) -> Decimal:
    """Quantise to paise, half-up, the way a printed bill rounds."""
    return amount.quantize(_PAISE, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class TelescopicSlab:
    """Rate applying ONLY to the units falling inside this slab.

    Attributes:
        upto_units: inclusive upper bound, monthly-equivalent.
        rate: rupees per unit.
    """

    upto_units: int
    rate: Decimal


@dataclass(frozen=True)
class NonTelescopicBand:
    """Rate applying to EVERY unit consumed, not just the excess.

    This is the class the whole product turns on. See ``docs/kseb-tariff.md`` §3:
    above the telescopic limit the slab table is discarded and one rate,
    selected by the *total*, is applied to all units including the first fifty.

    Attributes:
        upto_units: inclusive upper bound on total monthly-equivalent
            consumption, or ``None`` for the unbounded top band.
        rate: rupees per unit, applied to the total.
    """

    upto_units: Optional[int]
    rate: Decimal


@dataclass(frozen=True)
class ToDWindow:
    """One time-of-day zone and its multiplier on the normal energy rate."""

    name: str
    start_hour: int
    end_hour: int
    multiplier: Decimal

    def contains_hour(self, hour: int) -> bool:
        """Whether ``hour`` (0-23) falls in this window; wraps past midnight."""
        if self.start_hour <= self.end_hour:
            return self.start_hour <= hour < self.end_hour
        return hour >= self.start_hour or hour < self.end_hour


@dataclass(frozen=True)
class ToDSchedule:
    """Time-of-day re-pricing, behind a flag.

    ToD does **not** replace the slab structure -- it re-prices units inside it,
    so the two compose and the slab warning is shown first because it is the
    larger number.

    The percentages are Grade C: the legacy 2013 order gives 120/100/90 and
    coverage of the Dec 2024 order reports a 25% peak surcharge with a 10%
    daytime rebate. Both are in circulation, so :attr:`peak_multiplier_range`
    carries the range and :attr:`verified` is False.
    """

    windows: Tuple[ToDWindow, ...]
    eligible_above_units: int = 250
    peak_multiplier_range: Tuple[Decimal, Decimal] = (D("1.20"), D("1.25"))
    verified: bool = False

    def multiplier_at_hour(self, hour: int) -> Decimal:
        """Multiplier for ``hour``; 1.0 when no window claims it."""
        for window in self.windows:
            if window.contains_hour(hour):
                return window.multiplier
        return D(1)

    def multiplier_at(self, at: datetime) -> Decimal:
        """Multiplier for an instant, using its local hour."""
        return self.multiplier_at_hour(at.hour)


#: KSERC order dated 30.04.2013, effective 01.05.2013. Grade A that it exists,
#: Grade C on whether the Dec 2024 order replaced these percentages.
LEGACY_TOD = ToDSchedule(
    windows=(
        ToDWindow("normal", 6, 18, D("1.00")),
        ToDWindow("peak", 18, 22, D("1.20")),
        ToDWindow("off_peak", 22, 6, D("0.90")),
    ),
)


@dataclass(frozen=True)
class TariffOrder:
    """One dated, versioned tariff schedule.

    Every constant a bill is computed from lives in one of these, so correcting
    a rate is a one-object change and a historical bill can be recomputed
    against the order that was actually in force.

    Attributes:
        order_ref: citation, as it should appear in the app.
        source_url: where it came from.
        effective_from / effective_to: the window this order prices.
        telescopic_limit: monthly-equivalent units up to which the telescopic
            table applies -- 250. Above it the table is discarded entirely.
        telescopic_slabs: ascending, the last ending at ``telescopic_limit``.
        non_telescopic_bands: ascending, the last unbounded.
        duty_rate: electricity duty as a fraction of the energy charge. Grade B:
            the base (energy only, versus energy + fixed + surcharge) is
            unresolved, which is why the cliff figure the customer sees is
            energy charge only.
        meter_rent: flat rupees per month, by phase. Grade B.
        fixed_charges: per-phase ``((upto_units, rupees_per_month), ...)``, or
            ``None``. Grade C -- sources give ₹20, ₹40, ₹50-160 and ₹65 for the
            same thing. ``None`` means "unknown", and every caller must disclose
            the omission rather than substitute a guess.
        fuel_surcharge_per_unit: paise per unit as a Decimal, or ``None`` when
            the current quarter's value is unconfirmed.
        verified_against_gazette: False until someone has read the gazetted
            schedule. Displayed, not decorative.
    """

    order_ref: str
    source_url: str
    effective_from: date
    effective_to: Optional[date]

    telescopic_limit: int
    telescopic_slabs: Tuple[TelescopicSlab, ...]
    non_telescopic_bands: Tuple[NonTelescopicBand, ...]

    duty_rate: Decimal
    meter_rent: Mapping[Phase, Decimal]

    fixed_charges: Optional[Mapping[Phase, Tuple[Tuple[int, Decimal], ...]]] = None
    fuel_surcharge_per_unit: Optional[Decimal] = None

    tod: Optional[ToDSchedule] = None
    verified_against_gazette: bool = False

    def __post_init__(self) -> None:
        # Validated here rather than in energy_charge: a malformed table must
        # fail at load, where a human is looking, not on the twenty-eighth of
        # somebody's billing cycle.
        if not self.telescopic_slabs:
            raise TariffConfigurationError(f"{self.order_ref}: no telescopic slabs")
        bounds = [slab.upto_units for slab in self.telescopic_slabs]
        if bounds != sorted(bounds) or len(set(bounds)) != len(bounds):
            raise TariffConfigurationError(
                f"{self.order_ref}: telescopic slabs must ascend, got {bounds}"
            )
        if bounds[-1] != self.telescopic_limit:
            raise TariffConfigurationError(
                f"{self.order_ref}: top telescopic slab ends at {bounds[-1]} but the "
                f"telescopic limit is {self.telescopic_limit}; one of them is wrong "
                "and the gap between them would be billed at nothing"
            )
        if not self.non_telescopic_bands:
            raise TariffConfigurationError(f"{self.order_ref}: no non-telescopic bands")
        if self.non_telescopic_bands[-1].upto_units is not None:
            raise TariffConfigurationError(
                f"{self.order_ref}: the last non-telescopic band must be unbounded, "
                "or a consumer above it cannot be billed at all"
            )
        band_bounds = [
            band.upto_units
            for band in self.non_telescopic_bands[:-1]
        ]
        if any(b is None for b in band_bounds):
            raise TariffConfigurationError(
                f"{self.order_ref}: only the last non-telescopic band may be unbounded"
            )
        typed_bounds = [int(b) for b in band_bounds if b is not None]
        if typed_bounds != sorted(typed_bounds) or len(set(typed_bounds)) != len(
            typed_bounds
        ):
            raise TariffConfigurationError(
                f"{self.order_ref}: non-telescopic bands must ascend, got {typed_bounds}"
            )
        if typed_bounds and typed_bounds[0] <= self.telescopic_limit:
            raise TariffConfigurationError(
                f"{self.order_ref}: first non-telescopic band ends at {typed_bounds[0]}, "
                f"at or below the telescopic limit {self.telescopic_limit}"
            )

    # --------------------------------------------------------------- disclosure

    @property
    def unverified_items(self) -> Tuple[str, ...]:
        """Everything in this order a customer-facing figure must disclose."""
        missing: List[str] = []
        if self.fixed_charges is None:
            missing.append("fixed charge")
        if self.fuel_surcharge_per_unit is None:
            missing.append("fuel surcharge")
        return tuple(missing)


KSERC_2024_12_05__STEP1 = TariffOrder(
    order_ref="KSERC OP No. 18/2023, order dated 05.12.2024 (first-step rates)",
    source_url="https://www.erckerala.org/details?id=3",
    effective_from=date(2024, 12, 5),
    effective_to=date(2025, 3, 31),
    telescopic_limit=250,
    telescopic_slabs=(
        TelescopicSlab(50, D("3.25")),
        TelescopicSlab(100, D("4.05")),
        TelescopicSlab(150, D("5.10")),
        TelescopicSlab(200, D("6.95")),
        TelescopicSlab(250, D("8.20")),
    ),
    # Historical: no before/after pair was found for the non-telescopic bands,
    # so the step-2 figures are carried here rather than invented. Kept only so
    # a bill dated before 01.04.2025 can be recomputed with the right
    # telescopic set; see docs §2's known conflict.
    non_telescopic_bands=(
        NonTelescopicBand(300, D("6.40")),
        NonTelescopicBand(350, D("7.60")),
        NonTelescopicBand(400, D("7.95")),
        NonTelescopicBand(500, D("8.25")),
        NonTelescopicBand(None, D("9.20")),
    ),
    duty_rate=D("0.10"),
    meter_rent={Phase.SINGLE: D("6"), Phase.THREE: D("15")},
    fixed_charges=None,
    fuel_surcharge_per_unit=None,
    tod=LEGACY_TOD,
    verified_against_gazette=False,
)

#: The order in force today. Second step of the Dec 2024 order; KSERC rejected
#: the FY 2026-27 increase, so these stand to 31.03.2027.
KSERC_2024_12_05__STEP2 = TariffOrder(
    order_ref="KSERC OP No. 18/2023, order dated 05.12.2024 (second-step rates)",
    source_url="https://www.erckerala.org/details?id=3",
    effective_from=date(2025, 4, 1),
    effective_to=date(2027, 3, 31),
    telescopic_limit=250,
    telescopic_slabs=(
        TelescopicSlab(50, D("3.35")),
        TelescopicSlab(100, D("4.25")),
        TelescopicSlab(150, D("5.35")),
        TelescopicSlab(200, D("7.20")),
        TelescopicSlab(250, D("8.50")),
    ),
    non_telescopic_bands=(
        # The lowest-confidence number in the file: one source gives 6.40.
        # It sets the headline cliff figure, so it is docs §11 item 1.
        NonTelescopicBand(300, D("6.75")),
        NonTelescopicBand(350, D("7.60")),
        NonTelescopicBand(400, D("7.95")),
        NonTelescopicBand(500, D("8.25")),
        NonTelescopicBand(None, D("9.20")),
    ),
    duty_rate=D("0.10"),
    meter_rent={Phase.SINGLE: D("6"), Phase.THREE: D("15")},
    # Grade C, docs §4. Sources are irreconcilable and this is a bill
    # projection: absent and disclosed beats present and wrong.
    fixed_charges=None,
    fuel_surcharge_per_unit=None,
    tod=LEGACY_TOD,
    verified_against_gazette=False,
)

CURRENT_ORDER = KSERC_2024_12_05__STEP2


# --------------------------------------------------------------------- charges


def cycle_days_for(cycle: CycleType) -> float:
    """Nominal length of one cycle in days.

    Only a default. KSEB's reading dates drift and a cycle is not exactly 30 or
    61 days, so anything projecting against a real bill keys off the previous
    reading date instead.
    """
    return NOMINAL_CYCLE_DAYS["monthly" if cycle is CycleType.MONTHLY else "bi_monthly"]


def telescopic_limit(
    order: TariffOrder = CURRENT_ORDER, cycle: CycleType = CycleType.MONTHLY
) -> int:
    """Units up to which the telescopic table applies, scaled to the cycle."""
    return order.telescopic_limit * cycle.value


def is_telescopic(
    units: int,
    order: TariffOrder = CURRENT_ORDER,
    cycle: CycleType = CycleType.MONTHLY,
) -> bool:
    """Whether ``units`` is billed slab-by-slab rather than at one flat rate."""
    return units <= telescopic_limit(order, cycle)


def band_for(
    units: int,
    order: TariffOrder = CURRENT_ORDER,
    cycle: CycleType = CycleType.MONTHLY,
) -> Optional[NonTelescopicBand]:
    """The non-telescopic band containing ``units``, or None if telescopic."""
    if is_telescopic(units, order, cycle):
        return None
    n = cycle.value
    for band in order.non_telescopic_bands:
        if band.upto_units is None or units <= band.upto_units * n:
            return band
    raise TariffConfigurationError(  # pragma: no cover - __post_init__ forbids it
        f"{order.order_ref}: no unbounded band"
    )


def band_rate(
    units: int,
    order: TariffOrder = CURRENT_ORDER,
    cycle: CycleType = CycleType.MONTHLY,
) -> Optional[Decimal]:
    """The single rate applied to *every* unit, or None while telescopic."""
    band = band_for(units, order, cycle)
    return None if band is None else band.rate


def energy_charge(
    units: int,
    order: TariffOrder = CURRENT_ORDER,
    cycle: CycleType = CycleType.MONTHLY,
) -> Decimal:
    """Energy charge for ``units`` consumed over one billing cycle.

    Slab boundaries scale with the cycle: a bi-monthly consumer gets a 500-unit
    telescopic limit and doubled slab widths. Scaling the boundaries rather than
    halving the units avoids fractional-unit rounding and matches how the bill
    is printed; the two are identical, which
    ``test_bimonthly_is_twice_monthly_invariant`` asserts.

    Args:
        units: whole units (kWh) consumed in the cycle.
        order: the schedule in force.
        cycle: monthly or bi-monthly.

    Returns:
        Rupees, exact. Not quantised -- callers that display it use
        :func:`rupees`.

    Raises:
        ValueError: on negative or fractional units. A meter cannot have run
            backwards, and half a unit is not a thing KSEB bills.
    """
    if isinstance(units, bool) or not isinstance(units, int):
        raise ValueError(f"units must be a whole number of kWh, got {units!r}")
    if units < 0:
        raise ValueError(f"units must not be negative, got {units}")

    n = cycle.value
    if units <= order.telescopic_limit * n:
        total = D(0)
        lower = 0
        for slab in order.telescopic_slabs:
            upper = slab.upto_units * n
            if units <= lower:
                break
            total += (min(units, upper) - lower) * slab.rate
            lower = upper
        return total

    # Non-telescopic: ONE rate over ALL units. There is no `units - limit` term
    # here and there must never be one -- billing only the excess understates
    # the 250-unit cliff by 17.7x and makes the product's central claim false.
    band = band_for(units, order, cycle)
    assert band is not None  # unreachable: units > limit means non-telescopic
    return units * band.rate


def duty(energy: Decimal, order: TariffOrder = CURRENT_ORDER) -> Decimal:
    """Electricity duty on an energy charge.

    Grade B. The Kerala Electricity Duty Act's language is "10% of the price of
    energy indicated in the invoice", which is energy charge only -- but some
    secondary sources describe a wider base and one quotes 15%. That
    unresolved base is exactly why the figure the customer is shown at the
    cliff is energy charge alone.
    """
    return energy * order.duty_rate


def fixed_charge(
    units: int,
    order: TariffOrder = CURRENT_ORDER,
    cycle: CycleType = CycleType.MONTHLY,
    phase: Phase = Phase.SINGLE,
) -> Optional[Decimal]:
    """Fixed charge for the cycle, or ``None`` when it is not known.

    ``None`` is the honest answer for the shipped orders: docs §4 lists five
    mutually contradictory source claims for the same quantity. The charge is
    levied per month, so a bi-monthly bill carries two of them.
    """
    table = None if order.fixed_charges is None else order.fixed_charges.get(phase)
    if table is None:
        return None
    n = cycle.value
    for upto, amount in table:
        if units <= upto * n:
            return amount * n
    return table[-1][1] * n


def fuel_surcharge(
    units: int, order: TariffOrder = CURRENT_ORDER
) -> Optional[Decimal]:
    """Fuel surcharge (FCA/FPPCA) for ``units``, or ``None`` when unset.

    Per-unit and revised quarterly; no current value could be confirmed, so a
    projection that does not include it says so.
    """
    if order.fuel_surcharge_per_unit is None:
        return None
    return units * order.fuel_surcharge_per_unit


def effective_rate(
    units: int,
    order: TariffOrder = CURRENT_ORDER,
    cycle: CycleType = CycleType.MONTHLY,
) -> Decimal:
    """Average rupees per unit of energy charge. Zero units, zero rate."""
    if units <= 0:
        return D(0)
    return energy_charge(units, order, cycle) / units


# ------------------------------------------------------------------------ bill


@dataclass(frozen=True)
class Bill:
    """One cycle's charges, with the unknown components left unknown.

    :attr:`total` sums only what is known and :attr:`omissions` names what it
    left out, so a caller cannot accidentally present a partial bill as a whole
    one. There is deliberately no "estimated fixed charge" field to fall back
    on.
    """

    units: int
    cycle: CycleType
    phase: Phase
    telescopic: bool
    band_rate: Optional[Decimal]
    energy_charge: Decimal
    duty: Decimal
    meter_rent: Decimal
    fixed_charge: Optional[Decimal]
    fuel_surcharge: Optional[Decimal]
    order_ref: str
    verified: bool
    omissions: Tuple[str, ...] = ()

    @property
    def total(self) -> Decimal:
        """Sum of the known components only."""
        total = self.energy_charge + self.duty + self.meter_rent
        if self.fixed_charge is not None:
            total += self.fixed_charge
        if self.fuel_surcharge is not None:
            total += self.fuel_surcharge
        return total

    @property
    def complete(self) -> bool:
        """Whether every component of this bill is known."""
        return not self.omissions

    @property
    def confidence(self) -> Confidence:
        """A bill missing a component is an estimate, and is labelled as one."""
        return Confidence.MEASURED if self.complete else Confidence.ESTIMATED

    @property
    def effective_rate(self) -> Decimal:
        """Average rupees per unit of energy charge."""
        if self.units <= 0:
            return D(0)
        return self.energy_charge / self.units

    def disclosure(self) -> str:
        """One line naming what this bill does not include.

        Empty when nothing is missing, so a caller can render it unconditionally.
        """
        if not self.omissions:
            return ""
        return (
            "energy charge and duty only -- "
            + " and ".join(self.omissions)
            + (" are" if len(self.omissions) > 1 else " is")
            + " not included"
        )

    def as_dict(self) -> Dict[str, Any]:
        """Display payload. Rupees as floats, quantised to paise."""
        out: Dict[str, Any] = {
            "units": self.units,
            "cycle": self.cycle.name.lower(),
            "phase": self.phase.value,
            "telescopic": self.telescopic,
            "band_rate_inr_per_unit": (
                None if self.band_rate is None else float(rupees(self.band_rate))
            ),
            "energy_charge_inr": float(rupees(self.energy_charge)),
            "duty_inr": float(rupees(self.duty)),
            "meter_rent_inr": float(rupees(self.meter_rent)),
            "fixed_charge_inr": (
                None if self.fixed_charge is None else float(rupees(self.fixed_charge))
            ),
            "fuel_surcharge_inr": (
                None
                if self.fuel_surcharge is None
                else float(rupees(self.fuel_surcharge))
            ),
            "total_inr": float(rupees(self.total)),
            "effective_rate_inr_per_unit": float(
                self.effective_rate.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            ),
            "complete": self.complete,
            "omissions": list(self.omissions),
            "confidence": self.confidence.value,
            "order_ref": self.order_ref,
            "verified_against_gazette": self.verified,
        }
        if self.omissions:
            out["disclosure"] = self.disclosure()
        return out


def bill(
    units: int,
    order: TariffOrder = CURRENT_ORDER,
    cycle: CycleType = CycleType.MONTHLY,
    phase: Phase = Phase.SINGLE,
) -> Bill:
    """Assemble a full :class:`Bill`, unknown components included as ``None``."""
    energy = energy_charge(units, order, cycle)
    fixed = fixed_charge(units, order, cycle, phase)
    fuel = fuel_surcharge(units, order)
    omissions: List[str] = []
    if fixed is None:
        omissions.append("fixed charge")
    if fuel is None:
        omissions.append("fuel surcharge")
    return Bill(
        units=units,
        cycle=cycle,
        phase=phase,
        telescopic=is_telescopic(units, order, cycle),
        band_rate=band_rate(units, order, cycle),
        energy_charge=energy,
        duty=duty(energy, order),
        meter_rent=order.meter_rent[phase] * cycle.value,
        fixed_charge=fixed,
        fuel_surcharge=fuel,
        order_ref=order.order_ref,
        verified=order.verified_against_gazette,
        omissions=tuple(omissions),
    )


# -------------------------------------------------------------------- cliffs


def boundaries(
    order: TariffOrder = CURRENT_ORDER, cycle: CycleType = CycleType.MONTHLY
) -> Tuple[int, ...]:
    """Every consumption level at which the bill steps discontinuously.

    Computed from the order, never hardcoded: for a monthly consumer these are
    250, 300, 350, 400 and 500, and for a bi-monthly one they are all doubled.
    Each is a cliff because the new rate reaches back over every prior unit.
    """
    n = cycle.value
    edges = {order.telescopic_limit * n}
    for band in order.non_telescopic_bands:
        if band.upto_units is not None:
            edges.add(band.upto_units * n)
    return tuple(sorted(edges))


def next_boundary(
    units: int,
    order: TariffOrder = CURRENT_ORDER,
    cycle: CycleType = CycleType.MONTHLY,
) -> Optional[int]:
    """The next cliff strictly above ``units``, or None if there is none above.

    Not hardcoded to 250. A household already past 250 is heading for 300, 350,
    400 or the steepest edge in the whole tariff at 500, and a bi-monthly
    consumer's first cliff is 500 in the first place.
    """
    return next((edge for edge in boundaries(order, cycle) if edge > units), None)


def crossing_cost(
    units: int,
    order: TariffOrder = CURRENT_ORDER,
    cycle: CycleType = CycleType.MONTHLY,
) -> Optional[Decimal]:
    """Energy charge cost of buying the single unit past the next boundary.

    **Energy charge only**, deliberately. The duty base is unresolved (docs §11
    item 5) and the fixed-charge table is unusable (§4), so this is the largest
    figure that can be quoted without attaching an unverified number to it. It
    is also the number the ``slab_crossing_warning`` scenario asserts:
    ₹261.75 at the 250-unit boundary, not the ₹500-800 the calculator sites
    quote and not the ₹6.75 the incremental model produces.

    Returns:
        Rupees, or ``None`` when ``units`` is already above the last boundary.
    """
    edge = next_boundary(units, order, cycle)
    if edge is None:
        return None
    return energy_charge(edge + 1, order, cycle) - energy_charge(edge, order, cycle)


def crossing_cost_with_duty(
    units: int,
    order: TariffOrder = CURRENT_ORDER,
    cycle: CycleType = CycleType.MONTHLY,
) -> Optional[Decimal]:
    """:func:`crossing_cost` grossed up by electricity duty.

    Separate from :func:`crossing_cost` because the duty *base* is Grade B: if
    it turns out to include the fixed charge and the fuel surcharge this figure
    moves. Anything showing it to a customer must label it as including an
    unverified duty assumption.
    """
    cost = crossing_cost(units, order, cycle)
    if cost is None:
        return None
    return cost * (D(1) + order.duty_rate)


# ----------------------------------------------------------------- time of day


def tod_applies(
    units: int,
    order: TariffOrder = CURRENT_ORDER,
    cycle: CycleType = CycleType.MONTHLY,
    schedule: Optional[ToDSchedule] = None,
) -> bool:
    """Whether ToD re-pricing is in scope for this consumption level.

    Eligibility is above 250 units/month, which is exactly where the tariff
    stops being telescopic -- so wherever ToD legitimately applies there is one
    rate for all units and :func:`tod_energy_charge` is exact rather than
    apportioned.
    """
    schedule = schedule or order.tod
    if schedule is None:
        return False
    return units > schedule.eligible_above_units * cycle.value


def tod_energy_charge(
    units_by_hour: Mapping[int, float],
    order: TariffOrder = CURRENT_ORDER,
    cycle: CycleType = CycleType.MONTHLY,
    schedule: Optional[ToDSchedule] = None,
) -> Decimal:
    """Energy charge with each unit re-priced by the hour it was consumed.

    Composes with, rather than replaces, the slab logic: the rate comes from
    the total as always, then the ToD multiplier is applied per unit by
    timestamp. Above the telescopic limit that rate is a single number and the
    result is exact; below it the effective average rate is apportioned across
    the hours, which is an approximation -- and one that only arises if ToD is
    enabled outside its eligibility band.

    Args:
        units_by_hour: hour-of-day (0-23) to units consumed in that hour.
        order: the schedule in force.
        cycle: monthly or bi-monthly.
        schedule: ToD windows; defaults to the order's own.

    Returns:
        Rupees.
    """
    schedule = schedule or order.tod
    total_units = int(round(sum(units_by_hour.values())))
    base = energy_charge(total_units, order, cycle)
    if schedule is None or total_units <= 0:
        return base
    rate = base / total_units
    total = D(0)
    for hour, units in units_by_hour.items():
        total += (
            D(str(float(units))) * rate * schedule.multiplier_at_hour(int(hour))
        )
    return total


# ------------------------------------------------------------------ projection


@dataclass(frozen=True)
class Projection:
    """Where this cycle is heading, and how much that is worth believing.

    The interval is the point of this class. A day-7 extrapolation of a 60-day
    cycle is arithmetic, not evidence, and the module refuses to warn on one --
    ``usable`` is False and ``confidence`` is UNKNOWN until enough of the cycle
    has elapsed for the interval to mean something.
    """

    units_so_far: float
    projected_units: float
    lower_units: float
    upper_units: float
    elapsed_days: float
    cycle_days: float
    daily_rate: float
    confidence: Confidence
    cycle: CycleType
    #: Why this projection may not be used, when it may not be. Empty otherwise.
    reason: str = ""

    @property
    def fraction_elapsed(self) -> float:
        if self.cycle_days <= 0.0:
            return 0.0
        return min(1.0, self.elapsed_days / self.cycle_days)

    @property
    def days_remaining(self) -> float:
        return max(0.0, self.cycle_days - self.elapsed_days)

    @property
    def usable(self) -> bool:
        """Whether this projection may be shown or warned on."""
        return self.confidence is not Confidence.UNKNOWN

    def clears(self, boundary: int) -> bool:
        """Whether even the pessimistic end of the interval is past ``boundary``.

        Warning on the point estimate would fire every cycle that happens to
        start hot; warning on the lower bound fires when the household really
        is going to cross.
        """
        return self.usable and self.lower_units > float(boundary)

    def as_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "units_so_far": round(self.units_so_far, 3),
            "projected_units": round(self.projected_units, 1),
            "projection_low_units": round(self.lower_units, 1),
            "projection_high_units": round(self.upper_units, 1),
            "elapsed_days": round(self.elapsed_days, 2),
            "cycle_days": round(self.cycle_days, 2),
            "daily_rate_units": round(self.daily_rate, 3),
            "confidence": self.confidence.value,
            "cycle": self.cycle.name.lower(),
        }
        if self.reason:
            out["projection_withheld_because"] = self.reason
        return out


def _weighted_stats(
    daily: Sequence[float], half_life_days: float
) -> Tuple[float, float, float]:
    """Recency-weighted mean, standard deviation and effective sample size.

    Exponential weights with a one-week half-life, because a Kerala cycle that
    spans the pre-monsoon peak into the monsoon has a strongly declining daily
    profile and a flat mean over-projects it. The effective sample size
    ``(sum w)^2 / sum w^2`` is what a weighted mean's standard error divides by;
    with equal weights it collapses to n, as it should.
    """
    n = len(daily)
    if n == 0:
        return 0.0, 0.0, 0.0
    weights = [0.5 ** ((n - 1 - i) / max(half_life_days, 1e-6)) for i in range(n)]
    total_w = sum(weights)
    mean = sum(w * x for w, x in zip(weights, daily)) / total_w
    variance = sum(w * (x - mean) ** 2 for w, x in zip(weights, daily)) / total_w
    n_eff = (total_w * total_w) / sum(w * w for w in weights)
    return mean, math.sqrt(variance), n_eff


def project(
    *,
    units_so_far: float,
    elapsed_days: float,
    cycle_days: float,
    daily: Sequence[float] = (),
    cycle: CycleType = CycleType.MONTHLY,
    min_fraction: float = MIN_ELAPSED_FRACTION,
    z: float = DEFAULT_Z,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    min_cv: float = MIN_DAILY_CV,
    blocked: str = "",
) -> Projection:
    """Project cycle-end consumption with an interval and a confidence.

    Pure: no clock, no agent, no meter. Everything time-dependent is a
    parameter, which is what lets the whole projection be tested at a hundred
    combinations of elapsed days without simulating any of them.

    The interval is a one-sigma band combining two sources of error -- the
    uncertainty in the estimated daily rate (which shrinks with the square root
    of the days observed) and the natural variance of the days still to come::

        margin = z * sqrt(days_remaining * sd^2 + days_remaining^2 * se^2)

    Early in the cycle both terms are large, which is the arithmetic behind the
    "day 7 of 60 multiplies the error ~8.5x" note in the research: the interval
    is then far too wide to clear a boundary, and nothing is said.

    Args:
        units_so_far: units consumed since the cycle started.
        elapsed_days: days since the cycle started.
        cycle_days: length of the cycle.
        daily: completed whole-day totals, oldest first. Empty falls back to a
            flat mean, which is all a first partial day supports.
        cycle: monthly or bi-monthly, carried through for display.
        min_fraction: how much of the cycle must have elapsed before the
            projection may be used at all.
        z: interval half-width in standard deviations.
        half_life_days: recency-weighting half-life for the daily rate.
        min_cv: floor on the day-to-day coefficient of variation.
        blocked: non-empty to force an unusable projection with this reason --
            a solar property instrumented only for gross load, for instance,
            where the billed quantity is net import and the hub is measuring
            something else entirely.

    Returns:
        A :class:`Projection`. ``usable`` is False whenever it should not be
        acted on, and ``reason`` says why.
    """
    cycle_days = float(cycle_days)
    elapsed = max(0.0, float(elapsed_days))
    units = max(0.0, float(units_so_far))

    def _unusable(reason: str, rate: float = 0.0, projected: float = 0.0) -> Projection:
        return Projection(
            units_so_far=units,
            projected_units=projected,
            lower_units=0.0,
            upper_units=0.0,
            elapsed_days=elapsed,
            cycle_days=cycle_days,
            daily_rate=rate,
            confidence=Confidence.UNKNOWN,
            cycle=cycle,
            reason=reason,
        )

    if cycle_days <= 0.0:
        return _unusable("the billing cycle has no length")
    if blocked:
        return _unusable(blocked)
    if elapsed <= 0.0:
        return _unusable("the billing cycle has not started")

    if len(daily) >= 2:
        rate, sd, n_eff = _weighted_stats(list(daily), half_life_days)
    else:
        # One partial day of a bi-monthly cycle is a single sample; a flat mean
        # is all it supports, and the fraction gate below rejects it anyway.
        rate = units / elapsed
        sd, n_eff = 0.0, max(1.0, elapsed)

    # Floor the spread. Three identical days say the household is regular, not
    # that tomorrow is certain, and a zero-width interval would clear every
    # boundary it approached.
    sd = max(sd, min_cv * rate)
    n_eff = max(n_eff, 1.0)
    se = sd / math.sqrt(n_eff)

    remaining = max(0.0, cycle_days - elapsed)
    projected = units + remaining * rate
    margin = z * math.sqrt(remaining * sd * sd + (remaining * remaining) * se * se)

    fraction = elapsed / cycle_days
    if fraction < min_fraction:
        return _unusable(
            f"only {elapsed:.1f} of {cycle_days:.0f} days elapsed "
            f"({fraction:.0%} of the cycle); extrapolating this early "
            "multiplies the sampling error far beyond the size of the answer",
            rate=rate,
            projected=projected,
        )

    # Once the cycle is over the "projection" is the meter reading.
    confidence = Confidence.MEASURED if fraction >= 1.0 else Confidence.ESTIMATED
    return Projection(
        units_so_far=units,
        projected_units=projected,
        lower_units=max(0.0, projected - margin),
        upper_units=projected + margin,
        elapsed_days=elapsed,
        cycle_days=cycle_days,
        daily_rate=rate,
        confidence=confidence,
        cycle=cycle,
    )


# ---------------------------------------------------------------------- module


class TariffModule:
    """The tariff gauge, as an agent module.

    Registered like any other::

        agent.register("tariff", TariffModule.from_config(config))

    Reads one cumulative energy entity over the API -- and nothing else -- keeps
    a per-day picture of the cycle, and raises one FINANCIAL
    :data:`SLAB_WARNING` per boundary per cycle when the projection's lower
    bound clears a cliff. It never commands anything.

    Args:
        energy_entity: ``device.entity`` of the cumulative import meter, in kWh.
        export_entity: optional cumulative export meter for a net-metered
            property; subtracted from import.
        order: the tariff schedule in force.
        cycle: monthly or bi-monthly.
        phase: single or three phase. Affects fixed charge and meter rent only.
        cycle_days: real cycle length. Defaults to the nominal length, but a
            real install keys it off the previous reading date.
        tick_s: how often to re-project.
        tod_enabled: apply time-of-day re-pricing to reported bills.
        has_solar / measures_net_import: a solar property whose only
            instrumentation is a whole-house CT is measuring gross load while
            KSEB bills net import. Those two numbers can sit on opposite sides
            of the cliff, so the projection refuses to run rather than run
            wrong.
        min_fraction, z, half_life_days, min_cv: projection tuning; see
            :func:`project`.
    """

    #: Injected by ``agent.register``.
    agent: Any = None

    def __init__(
        self,
        *,
        energy_entity: str = DEFAULT_ENERGY_ENTITY,
        export_entity: Optional[str] = None,
        order: TariffOrder = CURRENT_ORDER,
        cycle: CycleType = CycleType.MONTHLY,
        phase: Phase = Phase.SINGLE,
        cycle_days: Optional[float] = None,
        tick_s: float = DEFAULT_TICK_S,
        tod_enabled: bool = False,
        has_solar: bool = False,
        measures_net_import: bool = False,
        min_fraction: float = MIN_ELAPSED_FRACTION,
        z: float = DEFAULT_Z,
        half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
        min_cv: float = MIN_DAILY_CV,
    ) -> None:
        self.energy_entity = energy_entity
        self.export_entity = export_entity
        self.order = order
        self.cycle = cycle
        self.phase = phase
        self.cycle_days = float(
            cycle_days if cycle_days is not None else cycle_days_for(cycle)
        )
        if self.cycle_days <= 0.0:
            raise TariffConfigurationError(
                f"cycle_days must be positive, got {self.cycle_days!r}"
            )
        self.tick_s = float(tick_s)
        self.tod_enabled = bool(tod_enabled)
        self.has_solar = bool(has_solar)
        self.measures_net_import = bool(measures_net_import)
        self.min_fraction = float(min_fraction)
        self.z = float(z)
        self.half_life_days = float(half_life_days)
        self.min_cv = float(min_cv)

        self._cycle_start: Optional[datetime] = None
        self._units = 0.0
        self._counters: Dict[str, float] = {}
        self._daily: Dict[date, float] = {}
        self._by_hour: Dict[int, float] = {}
        self._warned: Dict[int, datetime] = {}
        self._tick_handle: Any = None
        self._running = False
        #: Closed cycles, most recent last. Kept so the monthly report can be
        #: written without going back to the store.
        self.history: List[Dict[str, Any]] = []

    # -------------------------------------------------------------- assembly

    @classmethod
    def from_config(cls, config: Mapping[str, Any], **kwargs: Any) -> "TariffModule":
        """Build from a site config.

        The shape, which is the hub's own::

            tariff:
              energy_entity: db.meter_a_energy
              export_entity: db.meter_b_energy   # net-metered properties only
              cycle: bi_monthly
              cycle_days: 61
              phase: 3
              tod: false
              has_solar: false
              measures_net_import: false
              fixed_charges:                     # rupees per month, by slab top
                single: [[100, 65], [250, 110]]

        ``fixed_charges`` is accepted only from config, never from a default:
        the shipped orders carry ``None`` because the published sources cannot
        be reconciled, and the only figure worth billing from is one the
        customer's own bill confirms.
        """
        section: Mapping[str, Any] = dict(config.get("tariff") or {})
        order = section.get("order") or CURRENT_ORDER
        if not isinstance(order, TariffOrder):
            raise TariffConfigurationError(
                f"tariff.order must be a TariffOrder, got {type(order).__name__}"
            )
        fixed = section.get("fixed_charges")
        if fixed:
            order = replace(order, fixed_charges=_parse_fixed_charges(fixed))
        surcharge = section.get("fuel_surcharge_per_unit")
        if surcharge is not None:
            order = replace(order, fuel_surcharge_per_unit=D(str(surcharge)))

        kwargs.setdefault("order", order)
        kwargs.setdefault(
            "energy_entity", str(section.get("energy_entity", DEFAULT_ENERGY_ENTITY))
        )
        export = section.get("export_entity")
        kwargs.setdefault("export_entity", None if export is None else str(export))
        kwargs.setdefault("cycle", CycleType.parse(section.get("cycle", "monthly")))
        kwargs.setdefault("phase", _parse_phase(section.get("phase", 1)))
        if section.get("cycle_days") is not None:
            kwargs.setdefault("cycle_days", float(section["cycle_days"]))
        if section.get("tick_s") is not None:
            kwargs.setdefault("tick_s", float(section["tick_s"]))
        kwargs.setdefault("tod_enabled", bool(section.get("tod", False)))
        kwargs.setdefault("has_solar", bool(section.get("has_solar", False)))
        kwargs.setdefault(
            "measures_net_import", bool(section.get("measures_net_import", False))
        )
        for key in ("min_fraction", "z", "half_life_days", "min_cv"):
            if section.get(key) is not None:
                kwargs.setdefault(key, float(section[key]))
        return cls(**kwargs)

    # ------------------------------------------------------- module protocol

    def start(self) -> None:
        """Anchor the cycle, take a first reading and arm the tick."""
        self._running = True
        if self.agent is None:
            return
        if self._cycle_start is None:
            self._cycle_start = self.agent.clock.now
        if self.tick_s > 0.0 and self._tick_handle is None:
            self._tick_handle = self.agent.every(self.tick_s, self.tick, name="tariff")
        self.tick()

    def stop(self) -> None:
        """Cancel the tick. Leaves the cycle's accumulated state intact."""
        self._running = False
        clock = getattr(self.agent, "clock", None)
        if clock is not None and self._tick_handle is not None:
            clock.cancel(self._tick_handle)
        self._tick_handle = None

    def on_state(self, key: str, value: Any) -> None:
        """Accumulate a pushed meter reading."""
        if key not in self._counter_keys():
            return
        self._read(key, value)
        self._evaluate()

    def tick(self) -> None:
        """Poll the meter, roll the cycle if it ended, and re-project.

        Polling as well as listening is not redundancy for its own sake: a hub
        that restarts mid-cycle has no pushes to catch up on, and the periodic
        read is what re-anchors it against the meter's own total.
        """
        for key in self._counter_keys():
            self._read(key, self.agent.state_of(key) if self.agent else None)
        self._roll_cycle_if_due()
        self._evaluate()

    # --------------------------------------------------------------- reading

    def _counter_keys(self) -> Tuple[str, ...]:
        if self.export_entity:
            return (self.energy_entity, self.export_entity)
        return (self.energy_entity,)

    def _read(self, key: str, value: Any) -> None:
        """Fold one cumulative counter reading into the cycle.

        Anything that is not a finite number -- ``UNAVAILABLE``, ``None``, a NaN
        -- is discarded rather than treated as zero. The counter is cumulative,
        so the next good reading carries whatever was consumed during the gap;
        inventing a zero would silently under-bill the projection instead.
        """
        reading = _finite(value)
        if reading is None:
            return
        previous = self._counters.get(key)
        self._counters[key] = reading
        if previous is None:
            # First sight of this counter only anchors it: the total on the
            # meter is lifetime energy, not this cycle's.
            return
        delta = reading - previous
        if delta < 0.0:
            # The node rebooted and its accumulator restarted at zero, so the
            # new reading *is* the energy since the reset. Differencing across
            # it would subtract a month of somebody's consumption.
            delta = max(reading, 0.0)
        if delta <= 0.0:
            return
        if key == self.export_entity:
            delta = -delta
        self._accumulate(delta)

    def _accumulate(self, delta: float) -> None:
        now = self.agent.clock.now if self.agent is not None else None
        self._units = max(0.0, self._units + delta)
        if now is None:
            return
        day = now.date()
        self._daily[day] = self._daily.get(day, 0.0) + delta
        self._by_hour[now.hour] = self._by_hour.get(now.hour, 0.0) + delta

    # ------------------------------------------------------------- the cycle

    @property
    def cycle_start(self) -> Optional[datetime]:
        """When the current billing cycle began, per the last meter reading."""
        return self._cycle_start

    @property
    def cycle_end(self) -> Optional[datetime]:
        if self._cycle_start is None:
            return None
        return self._cycle_start + timedelta(days=self.cycle_days)

    @property
    def units_so_far(self) -> float:
        """Units consumed since the cycle started."""
        return self._units

    @property
    def warned_boundaries(self) -> Tuple[int, ...]:
        """Boundaries already warned about in this cycle, ascending."""
        return tuple(sorted(self._warned))

    def begin_cycle(self, at: datetime) -> None:
        """Start a fresh billing cycle at ``at``, discarding this one's totals.

        Called on a meter-reading date. Clears the warned set: a new cycle is a
        new chance to cross, and a customer who was warned in April must be
        warned again in May.
        """
        self._cycle_start = at
        self._units = 0.0
        self._daily.clear()
        self._by_hour.clear()
        self._warned.clear()

    def _roll_cycle_if_due(self) -> None:
        if self.agent is None or self._cycle_start is None:
            return
        now = self.agent.clock.now
        # A loop, not an if: a hub that was down for a fortnight comes back to
        # find more than one cycle has ended.
        while True:
            end = self.cycle_end
            if end is None or now < end:
                return
            self._close_cycle(end)

    def _close_cycle(self, at: datetime) -> None:
        """Record the finished cycle and start the next one at its boundary."""
        final = self.final_bill()
        record = {
            "cycle_start": self._cycle_start,
            "cycle_end": at,
            "units": self._units,
            "bill": final.as_dict(),
        }
        self.history.append(record)
        store = getattr(self.agent, "store", None)
        if store is not None and hasattr(store, "log_event"):
            store.log_event(
                "tariff_cycle_closed",
                at,
                units=round(self._units, 3),
                energy_charge_inr=float(rupees(final.energy_charge)),
                telescopic=final.telescopic,
            )
        self.begin_cycle(at)

    # ---------------------------------------------------------- the projection

    def completed_days(self) -> List[float]:
        """Whole days fully inside the cycle so far, oldest first.

        A cycle that starts at 09:00 has a partial first day and today is
        partial by definition; including either would drag the daily rate down
        and under-project the month.
        """
        if self.agent is None or self._cycle_start is None:
            return []
        now = self.agent.clock.now
        start = self._cycle_start
        started_at_midnight = (start.hour, start.minute, start.second) == (0, 0, 0)
        first = start.date() if started_at_midnight else start.date() + timedelta(days=1)
        last = now.date() - timedelta(days=1)
        out: List[float] = []
        day = first
        while day <= last:
            out.append(self._daily.get(day, 0.0))
            day += timedelta(days=1)
        return out

    def elapsed_days(self) -> float:
        if self.agent is None or self._cycle_start is None:
            return 0.0
        return max(
            0.0, (self.agent.clock.now - self._cycle_start).total_seconds() / 86400.0
        )

    def _blocked_reason(self) -> str:
        if self.has_solar and not self.measures_net_import:
            return (
                "this property has solar but is instrumented for gross household "
                "load; KSEB bills net import at the service entrance, and the two "
                "figures can sit on opposite sides of the same cliff"
            )
        return ""

    def projection(self) -> Projection:
        """Project this cycle's consumption, with its interval and confidence."""
        return project(
            units_so_far=self._units,
            elapsed_days=self.elapsed_days(),
            cycle_days=self.cycle_days,
            daily=self.completed_days(),
            cycle=self.cycle,
            min_fraction=self.min_fraction,
            z=self.z,
            half_life_days=self.half_life_days,
            min_cv=self.min_cv,
            blocked=self._blocked_reason(),
        )

    def projected_bill(self) -> Optional[Bill]:
        """The bill this cycle is heading for, or None while unprojectable."""
        proj = self.projection()
        if not proj.usable:
            return None
        return self.bill_for(int(round(proj.projected_units)))

    def final_bill(self) -> Bill:
        """The bill for what the meter has actually recorded so far."""
        return self.bill_for(int(round(self._units)))

    def bill_for(self, units: int) -> Bill:
        """Bill ``units`` against this site's order, cycle and phase."""
        return bill(units, self.order, self.cycle, self.phase)

    def tod_bill_units(self) -> Dict[int, float]:
        """Units by hour-of-day for this cycle, for time-of-day pricing."""
        return dict(self._by_hour)

    def tod_charge(self) -> Optional[Decimal]:
        """This cycle's energy charge re-priced by hour, or None when off.

        Behind the flag deliberately: ToD rollout is gated on metering, the
        percentages are Grade C, and a household without a ToD-capable meter
        that saw ToD figures would be reading a bill it is not being sent.
        """
        if not self.tod_enabled:
            return None
        units = int(round(self._units))
        if not tod_applies(units, self.order, self.cycle):
            return None
        return tod_energy_charge(self._by_hour, self.order, self.cycle)

    # ------------------------------------------------------------- the warning

    def _evaluate(self) -> None:
        """Warn if the projection has genuinely cleared the next cliff."""
        if self.agent is None or self._cycle_start is None:
            return
        proj = self.projection()
        if not proj.usable:
            return
        boundary = next_boundary(int(self._units), self.order, self.cycle)
        if boundary is None or boundary in self._warned:
            return
        if not proj.clears(boundary):
            return
        self._warn(boundary, proj)

    def _warn(self, boundary: int, proj: Projection) -> None:
        """Raise the one alert this module exists to raise."""
        at_boundary = energy_charge(boundary, self.order, self.cycle)
        one_over = energy_charge(boundary + 1, self.order, self.cycle)
        cost = one_over - at_boundary
        projected_units = int(round(proj.projected_units))
        projected = self.bill_for(projected_units)
        rate_over = band_rate(boundary + 1, self.order, self.cycle)
        now = self.agent.clock.now

        detail: Dict[str, Any] = {
            # Named, never assumed: 250 is the monthly telescopic limit, a
            # bi-monthly consumer's is 500, and a household already past 250 is
            # heading for the next edge up.
            "boundary_units": boundary,
            "energy_charge_at_boundary_inr": float(rupees(at_boundary)),
            "energy_charge_one_unit_over_inr": float(rupees(one_over)),
            "crossing_cost_inr": float(rupees(cost)),
            "band_rate_inr_per_unit": (
                None if rate_over is None else float(rupees(rate_over))
            ),
            "telescopic": is_telescopic(projected_units, self.order, self.cycle),
            "projected_energy_charge_inr": float(rupees(projected.energy_charge)),
            "cycle": self.cycle.name.lower(),
            "phase": self.phase.value,
            "order_ref": self.order.order_ref,
            "verified_against_gazette": self.order.verified_against_gazette,
            "includes_fixed_charge": projected.fixed_charge is not None,
            "omissions": list(projected.omissions),
            "disclosure": projected.disclosure(),
        }
        detail.update(proj.as_dict())

        alert = Alert(
            type=SLAB_WARNING,
            tier=AlertTier.FINANCIAL,
            message=self._message(boundary, cost, at_boundary, one_over, proj),
            at=now,
            rupees=float(rupees(cost)),
            detail=detail,
        )
        self.agent.raise_alert(alert)
        # Recorded whether or not the notification policy let it through: the
        # cap decides whether the customer is interrupted, not whether the hub
        # keeps repeating itself at it.
        self._warned[boundary] = now
        store = getattr(self.agent, "store", None)
        if store is not None and hasattr(store, "record"):
            store.record("tariff_projected_units", proj.projected_units, now)

    def _message(
        self,
        boundary: int,
        cost: Decimal,
        at_boundary: Decimal,
        one_over: Decimal,
        proj: Projection,
    ) -> str:
        """Plain language, in rupees, with the mechanism stated.

        Rupees rather than units because that is what a household reasons in,
        and the mechanism because "one rate, all units" is the fact that makes
        forty extra units cost far more than forty units' worth.
        """
        rate = band_rate(boundary + 1, self.order, self.cycle)
        rate_text = "" if rate is None else f" at Rs {rupees(rate)} a unit"
        return (
            f"On course for about {proj.projected_units:.0f} units this cycle, "
            f"past {boundary}. The unit after {boundary} costs Rs {rupees(cost)}, "
            f"because crossing re-bills every unit{rate_text}: "
            f"Rs {rupees(at_boundary)} becomes Rs {rupees(one_over)}. "
            "Estimated from this cycle so far; energy charge only, "
            "fixed charge not included."
        )

    def snapshot(self) -> Dict[str, Any]:
        """Everything the app needs for the gauge, in one dict."""
        proj = self.projection()
        out: Dict[str, Any] = {
            "cycle_start": self._cycle_start,
            "cycle_days": self.cycle_days,
            "boundaries": list(boundaries(self.order, self.cycle)),
            "next_boundary_units": next_boundary(
                int(self._units), self.order, self.cycle
            ),
            "warned_boundaries": list(self.warned_boundaries),
            "bill_so_far": self.final_bill().as_dict(),
        }
        out.update(proj.as_dict())
        projected = self.projected_bill()
        if projected is not None:
            out["projected_bill"] = projected.as_dict()
        return out

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<TariffModule units={self._units:.1f} cycle={self.cycle.name.lower()} "
            f"warned={list(self.warned_boundaries)}>"
        )


# ----------------------------------------------------------------- config bits


def _parse_phase(value: Any) -> Phase:
    if isinstance(value, Phase):
        return value
    text = str(value).strip().lower()
    if text in ("1", "single", "single_phase", "1-phase"):
        return Phase.SINGLE
    if text in ("3", "three", "three_phase", "3-phase"):
        return Phase.THREE
    raise TariffConfigurationError(
        f"unknown connection phase {value!r}; expected 'single' or 'three'"
    )


def _parse_fixed_charges(
    spec: Mapping[str, Any]
) -> Dict[Phase, Tuple[Tuple[int, Decimal], ...]]:
    """Turn a config block into a per-phase fixed-charge table.

    Rupees **per month**, keyed by the slab's top. Only ever reached when a
    site has supplied figures from its own bill -- there is no default, because
    the published sources contradict each other by a factor of three.
    """
    out: Dict[Phase, Tuple[Tuple[int, Decimal], ...]] = {}
    for phase_key, rows in spec.items():
        phase = _parse_phase(phase_key)
        table: List[Tuple[int, Decimal]] = []
        for row in rows:
            try:
                upto, amount = row
            except (TypeError, ValueError):
                raise TariffConfigurationError(
                    f"fixed charge row {row!r} must be [units, rupees]"
                ) from None
            table.append((int(upto), D(str(amount))))
        table.sort(key=lambda item: item[0])
        out[phase] = tuple(table)
    return out


def _finite(value: Any) -> Optional[float]:
    """A float, or None for anything that is not a usable number.

    ``UNAVAILABLE`` from the API is not a number and never compares as one; it
    lands here as an unusable reading, which is the whole point of the
    sentinel.
    """
    if isinstance(value, bool) or value is None:
        return None
    if not isinstance(value, (int, float, Decimal)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):  # pragma: no cover - defensive
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number
