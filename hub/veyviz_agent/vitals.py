"""Appliance health: a four-week rolling baseline, and the discipline not to use it.

WHAT THIS MODULE MEASURES
-------------------------
Per appliance, from the circuit meter and nothing else:

* **duty cycle** -- the fraction of each on/off period the machine is running,
* **startup spike** -- peak current (and watts) in the first seconds of a cycle,
  which is the motor's health written down,
* **mean running watts** -- what it draws while it is actually working,
* **cycles per hour** -- how often it wakes up.

Four weeks of those, per appliance, rolling. A deviation above
:data:`DEVIATION_THRESHOLD` (20%) is worth saying something about.

WHY THE TEMPERATURE TERM IS NOT OPTIONAL
----------------------------------------
A fridge in Kochi runs a 30% duty cycle in January and 45% in May. Nothing is
wrong with it. Its compressor is fighting a kitchen that is eight degrees
hotter, exactly as designed.

A module that compared this week's duty cycle against a flat four-week mean
would therefore send every customer in the state an alert about every
thermostatic appliance they own, in the same week, every summer -- and each one
would be wrong. It would also be the *last* alert any of those customers read,
which is the real damage: the notification budget is two non-critical pushes a
month (``notify.py``), and spending them on the weather means the month the
fridge really does fail, nobody is listening.

So the baseline is not a number, it is a line: each metric is regressed against
the ambient temperature the appliance is actually fighting, and "expected" means
*expected at today's temperature*. ``test_summer_does_not_trigger_every_
appliance`` is that promise written as a test, and it checks both halves --
that the hot week raises no alert, and that the naive flat comparison it
replaced would have flagged every appliance in the house.

Three things follow from taking that seriously:

* When the fit has no temperature spread to work with -- a fortnight of
  identical weather -- there is no slope, and a temperature-sensitive metric is
  then judged only while the ambient stays near where it was learned. Outside
  that, the module says *"not judged"* and why. Silence beats a wrong number.
* A fit is not extrapolated more than :data:`MAX_EXTRAPOLATION_C` beyond the
  temperatures it was built from. A line fitted between 26 C and 30 C has
  nothing to say about 41 C.
* The ambient sensor is preferably the *room's* own, not the outdoor one. The
  fridge is fighting the kitchen.

CREEP IS WEAR. A STEP IS A FAULT.
---------------------------------
The same 25% rise means two entirely different things depending on its shape:

* **Creep** -- a duty cycle drifting up two percent a week for a month is a door
  seal perishing, a filter loading, a bearing going. It is wear. It belongs in
  the monthly report, and interrupting somebody's evening with it would be
  absurd: nothing about it is different today than it was yesterday.
* **Step** -- a duty cycle that was flat for three weeks and jumped on Tuesday
  is a fault, or something left on. A door left ajar, a thermostat stuck, a
  geyser somebody switched on and forgot. It is actionable *today*, it is
  costing money *now*, and it gets the financial tier and a rupee figure.

:func:`classify_change` distinguishes them by fitting both shapes to the daily
residuals and keeping whichever explains the data better -- a step model and a
trend model, both with two parameters, compared on sum of squares so neither is
favoured by having more freedom. Crucially it runs on the *temperature-
normalised* residuals: a heat wave is a step change in duty cycle, and a
classifier that had not removed the weather first would call every May a fault.

THE REGISTRY, AND WHAT IT IS NOT ALLOWED TO DO
----------------------------------------------
Make, model, year and rating let an appliance be compared against its class and
not only against itself -- a 2019 direct-cool fridge drawing 210 W while
running is drawing far more than its class does, and that is knowable on day
one rather than after four weeks of history.

But class norms never raise an alert on their own. They are a broad prior over
a market, they cannot know about the customer's ambient, their door-opening
habits or what is in the machine, and an alert on day one that says "your fridge
is unusual" is an alert about our statistics rather than about their house. The
comparison appears in :meth:`VitalsModule.report`, labelled
:data:`~veyviz_agent.types.Confidence.ESTIMATED`, and that is all it does.

WHAT THIS MODULE NEVER DOES
---------------------------
It never actuates -- there is no call to ``agent.command`` in this file, and
``test_vitals_never_actuates`` reads the source to prove it. An appliance behaving
oddly is a thing to tell somebody about, not a thing to switch off: the socket
it is plugged into may have an immersion rod or a CPAP machine in it, which is
why ``rules.py`` refuses to automate sockets at all.

It also never raises SAFETY. SAFETY is uncapped and is what wakes a household at
3am; a fridge is not that, and a module that reached for the uncapped tier to
make sure its message got through would be taking the budget that a leak sensor
needs. ``test_vitals_never_raises_safety`` holds that line.
"""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import (
    Any,
    Deque,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from veyviz_agent.tariff import CURRENT_ORDER, CycleType, TariffOrder, energy_charge, rupees
from veyviz_agent.types import Alert, AlertTier, Confidence, Reading

_LOG = logging.getLogger("veyviz.vitals")

__all__ = [
    "VitalsConfigurationError",
    "DEVIATION_THRESHOLD",
    "BASELINE_WINDOW_DAYS",
    "RECENT_WINDOW_DAYS",
    "MIN_BASELINE_CYCLES",
    "MIN_BASELINE_DAYS",
    "MIN_RECENT_CYCLES",
    "MIN_TEMP_SPAN_C",
    "MIN_TEMP_R2",
    "MAX_EXTRAPOLATION_C",
    "MAX_UNMODELLED_TEMP_DELTA_C",
    "MIN_SHAPE_POINTS",
    "APPLIANCE_WEAR",
    "APPLIANCE_STEP",
    "DUTY_CYCLE",
    "RUNNING_W",
    "STARTUP_W",
    "STARTUP_A",
    "CYCLES_PER_HOUR",
    "METRIC_ORDER",
    "METRIC_UNITS",
    "TEMPERATURE_SENSITIVE_METRICS",
    "ChangeShape",
    "ChangeAnalysis",
    "ClassNorm",
    "CLASS_NORMS",
    "Appliance",
    "CycleRecord",
    "MetricBaseline",
    "Baseline",
    "Deviation",
    "Judgement",
    "classify_change",
    "fit_metric_baseline",
    "VitalsModule",
]


class VitalsConfigurationError(ValueError):
    """An appliance definition that cannot work, refused at load time."""


# ------------------------------------------------------------------ constants

#: Deviation from the temperature-adjusted expectation that is worth reporting.
#: Twenty percent is well outside the week-to-week spread of a healthy machine
#: once the weather has been taken out, and comfortably inside the range that a
#: perished seal or a stuck thermostat produces.
DEVIATION_THRESHOLD = 0.20

#: The rolling baseline window. Four weeks covers a full spread of household
#: routine -- weekends, a visit, a week of rain -- without reaching back to a
#: season that no longer describes the house.
BASELINE_WINDOW_DAYS = 28.0

#: The window being judged. It is excluded from the baseline: a rolling mean
#: that included the fault would quietly absorb it, and the alert would fade out
#: over a fortnight exactly as the machine got worse.
RECENT_WINDOW_DAYS = 3.0

#: Cycles required in the baseline window before anything is judged.
MIN_BASELINE_CYCLES = 20
#: Days the baseline must span. Two weeks rather than four, so a machine that
#: was already failing at handover is not ignored for a month; the window then
#: rolls out to four as the history accumulates.
MIN_BASELINE_DAYS = 14.0
#: Cycles required in the recent window. Below this the mean is one bad
#: afternoon rather than a change in behaviour.
MIN_RECENT_CYCLES = 4

#: Ambient span the baseline needs before a temperature slope is fitted at all.
MIN_TEMP_SPAN_C = 3.0
#: Fraction of variance the temperature term must explain before it is adopted.
#: A slope fitted through noise is worse than no slope: it would move the
#: expectation confidently in whichever direction the noise leaned.
MIN_TEMP_R2 = 0.25
#: How far past the fitted temperature range the line may be used. A fit built
#: between 26 C and 30 C is not evidence about 41 C.
MAX_EXTRAPOLATION_C = 3.0
#: How far the ambient may drift from where an *unnormalised* baseline was
#: learned before a temperature-sensitive metric stops being judged.
MAX_UNMODELLED_TEMP_DELTA_C = 2.0

#: Daily points needed before creep and step can be told apart.
MIN_SHAPE_POINTS = 8
#: Fraction of the flat model's error a shape must remove before the change is
#: called systematic rather than noise.
MIN_EXPLAINED = 0.30
#: How much better one shape must fit than the other before it is named. Below
#: this the shape is UNKNOWN, which is treated as wear -- claiming a fault
#: needs evidence of suddenness, and the quiet tier is the safe default.
SHAPE_MARGIN = 0.10

#: Seconds after a cycle starts during which the startup spike is measured.
#: Long enough for a compressor's locked-rotor draw to be sampled, short enough
#: that it cannot pick up the steady running load.
SPIKE_WINDOW_S = 15.0

#: Longest gap between usable samples that is still one continuous observation.
#: Past it the open cycle is abandoned: a hub that was rebooting for ten minutes
#: did not watch a ten-minute compressor run.
MAX_SAMPLE_GAP_S = 900.0

DEFAULT_TICK_S = 60.0
DEFAULT_EVALUATE_EVERY_S = 6.0 * 3600.0
DEFAULT_REFIT_EVERY_S = 24.0 * 3600.0
#: One alert per appliance per shape per week. The notification cap already
#: protects the customer's attention; this protects the in-app log, which is
#: where somebody goes to find out what has been happening.
DEFAULT_ALERT_COOLDOWN_S = 7.0 * 86400.0

#: Cycles held in memory per appliance. Four weeks of a fridge at two cycles an
#: hour is about 1,400.
DEFAULT_MAX_RECORDS = 4000

#: Units a household is assumed to use in a month when the tariff module has no
#: usable projection yet. Only ever used to price a *marginal* change, and the
#: resulting figure is ESTIMATED.
DEFAULT_TYPICAL_MONTHLY_UNITS = 200

#: Alert types. Named constants so a rename cannot make an assertion vacuous.
APPLIANCE_WEAR = "appliance_wear"
APPLIANCE_STEP = "appliance_step"

#: Event and series names in the store.
CYCLE_EVENT = "vitals.cycle"
DEVIATION_EVENT = "vitals.deviation"
REBASELINE_EVENT = "vitals.rebaselined"

# ------------------------------------------------------------------- metrics

DUTY_CYCLE = "duty_cycle"
RUNNING_W = "running_w"
STARTUP_W = "startup_w"
STARTUP_A = "startup_a"
CYCLES_PER_HOUR = "cycles_per_hour"

#: Deterministic ordering, so an appliance with two equally large deviations
#: always reports the same one and a test cannot pass by dictionary luck.
METRIC_ORDER: Tuple[str, ...] = (
    DUTY_CYCLE,
    RUNNING_W,
    STARTUP_A,
    STARTUP_W,
    CYCLES_PER_HOUR,
)

METRIC_UNITS: Dict[str, str] = {
    DUTY_CYCLE: "",
    RUNNING_W: "W",
    STARTUP_W: "W",
    STARTUP_A: "A",
    CYCLES_PER_HOUR: "/h",
}

#: Metrics that move with the ambient temperature and therefore may not be
#: judged against a flat mean. The startup spike is a property of the motor and
#: the supply, not of the weather, so it is judged either way.
TEMPERATURE_SENSITIVE_METRICS = frozenset({DUTY_CYCLE, RUNNING_W, CYCLES_PER_HOUR})

#: Plain language for each metric, used in the customer-facing message.
METRIC_PHRASE: Dict[str, str] = {
    DUTY_CYCLE: "is running for a larger share of the time",
    RUNNING_W: "is drawing more power while it runs",
    STARTUP_W: "is taking more power to start",
    STARTUP_A: "is drawing more current to start",
    CYCLES_PER_HOUR: "is switching on more often",
}


class ChangeShape(str, Enum):
    """How a deviation arrived, which is what decides what it means."""

    #: Flat, then a jump, then flat. A fault, or something left on.
    STEP = "step"
    #: A drift over weeks. Wear.
    CREEP = "creep"
    #: No systematic change; whatever moved, moved back.
    STEADY = "steady"
    #: Not enough days to tell the two apart. Treated as wear, because calling
    #: something a fault is a claim that it happened suddenly.
    UNKNOWN = "unknown"


# --------------------------------------------------------------- class norms


@dataclass(frozen=True)
class ClassNorm:
    """Broad expectations for a class of appliance.

    Every field is optional because a norm nobody has evidence for is left
    empty rather than filled with a plausible number -- the same rule the
    tariff's Grade C fixed charges follow. A missing norm produces no
    comparison; it never produces a guess.

    Attributes:
        name: class key, as an install survey would record it.
        duty_cycle: typical fraction of the time the machine runs.
        running_fraction_of_rated: running draw as a share of the nameplate
            rating. Nameplate is a maximum, and most machines sit below it.
        startup_multiple: startup spike as a multiple of the running draw.
        cycles_per_hour: typical wake-ups an hour.
        temperature_sensitive: whether its workload tracks the ambient. This is
            the flag that decides whether an unnormalised baseline may be used
            once the weather has moved.
        tolerance: how wide the class is. Class norms are much broader than an
            appliance's own history, and comparing against one at the same 20%
            would be pretending otherwise.
    """

    name: str
    duty_cycle: Optional[float] = None
    running_fraction_of_rated: Optional[float] = None
    startup_multiple: Optional[float] = None
    cycles_per_hour: Optional[float] = None
    temperature_sensitive: bool = False
    tolerance: float = 0.50


#: Classes the hub knows. Deliberately few and deliberately coarse.
CLASS_NORMS: Dict[str, ClassNorm] = {
    "refrigerator": ClassNorm(
        name="refrigerator",
        duty_cycle=0.35,
        running_fraction_of_rated=0.95,
        startup_multiple=6.0,
        cycles_per_hour=2.0,
        temperature_sensitive=True,
    ),
    "air_conditioner": ClassNorm(
        name="air_conditioner",
        duty_cycle=0.55,
        running_fraction_of_rated=0.90,
        startup_multiple=6.0,
        cycles_per_hour=1.5,
        temperature_sensitive=True,
    ),
    "water_heater": ClassNorm(
        name="water_heater",
        duty_cycle=0.10,
        running_fraction_of_rated=1.0,
        startup_multiple=1.0,
        cycles_per_hour=0.3,
        # A resistive element's draw is set by the supply voltage, not by the
        # weather. What changes with the season is how long it runs, and that
        # is inlet water temperature rather than air -- which the hub does not
        # measure, so it is not claimed here.
        temperature_sensitive=False,
    ),
    "pump": ClassNorm(
        name="pump",
        duty_cycle=0.05,
        running_fraction_of_rated=0.85,
        startup_multiple=4.0,
        cycles_per_hour=0.2,
        temperature_sensitive=False,
    ),
    "washing_machine": ClassNorm(
        name="washing_machine",
        running_fraction_of_rated=0.60,
        startup_multiple=3.0,
        temperature_sensitive=False,
    ),
    "fan": ClassNorm(
        name="fan",
        running_fraction_of_rated=0.90,
        startup_multiple=3.5,
        temperature_sensitive=False,
    ),
}


def _norm_for(class_name: str) -> Optional[ClassNorm]:
    return CLASS_NORMS.get(str(class_name).strip().lower().replace(" ", "_"))


# ------------------------------------------------------------------ appliance


@dataclass(frozen=True)
class Appliance:
    """One machine the hub watches, and how it can see it.

    Attributes:
        name: registry key, e.g. ``"fridge"``.
        power_entity: ``device.entity`` of the meter on its circuit. Required:
            without a meter there is nothing to baseline, and an appliance the
            hub cannot measure is one it must not have opinions about.
        current_entity: RMS current on the same circuit. Optional, and worth
            having: the startup spike is a current measurement, and current
            survives an inverter's modified sine wave when watts do not.
        ambient_entity: the temperature this machine is fighting. The room's own
            sensor beats the outdoor one -- a fridge is fighting the kitchen --
            and the module falls back to the site's outdoor sensor when the room
            has none.
        appliance_class: key into :data:`CLASS_NORMS`.
        room, make, model, year: the registry. Make and model are what let a
            comparison against class norms mean anything.
        rated_w: nameplate rating, for the class comparison.
        off_max_w: at or below this the machine is off.
        running_w: above this it is running. Between the two is a transition,
            counted as neither, which stops a compressor ramping down from
            producing a cycle a second.
        temperature_sensitive: override for the class norm's flag.
    """

    name: str
    power_entity: str
    current_entity: Optional[str] = None
    ambient_entity: Optional[str] = None
    appliance_class: str = ""
    room: Optional[str] = None
    make: Optional[str] = None
    model: Optional[str] = None
    year: Optional[int] = None
    rated_w: Optional[float] = None
    off_max_w: float = 5.0
    running_w: float = 30.0
    label: str = ""
    temperature_sensitive: Optional[bool] = None

    def __post_init__(self) -> None:
        if not self.power_entity:
            raise VitalsConfigurationError(
                f"{self.name}: no power_entity. Appliance health is measured "
                "from the circuit meter; there is nothing else to measure it "
                "from and a baseline built on a commanded state would be a "
                "baseline of the hub's own intentions."
            )
        if self.off_max_w >= self.running_w:
            raise VitalsConfigurationError(
                f"{self.name}: off_max_w ({self.off_max_w}) must be below "
                f"running_w ({self.running_w})"
            )
        if self.appliance_class and _norm_for(self.appliance_class) is None:
            raise VitalsConfigurationError(
                f"{self.name}: unknown appliance_class {self.appliance_class!r}; "
                f"known classes are {sorted(CLASS_NORMS)}"
            )

    @property
    def title(self) -> str:
        return self.label or self.name

    @property
    def norm(self) -> Optional[ClassNorm]:
        """The class norm for this appliance, or None if its class is unknown."""
        return _norm_for(self.appliance_class) if self.appliance_class else None

    @property
    def weather_driven(self) -> bool:
        """Whether its workload tracks the ambient temperature.

        Defaults to True when nothing is known. That is the conservative
        direction: assuming a machine is weather-driven costs a few alerts that
        are withheld as "not judged" in unusual weather, while assuming it is
        not costs an alert to every customer in the state every May.
        """
        if self.temperature_sensitive is not None:
            return bool(self.temperature_sensitive)
        norm = self.norm
        return True if norm is None else norm.temperature_sensitive

    def describe(self) -> str:
        bits = [self.title]
        if self.make or self.model:
            bits.append(" ".join(x for x in (self.make, self.model) if x))
        if self.year:
            bits.append(str(self.year))
        return ", ".join(bits)

    @classmethod
    def from_mapping(cls, name: str, spec: Mapping[str, Any]) -> "Appliance":
        """Build one appliance from a site config's ``vitals.appliances`` entry."""
        data = dict(spec or {})
        known = set(cls.__dataclass_fields__) - {"name"}
        unknown = set(data) - known
        if unknown:
            raise VitalsConfigurationError(
                f"{name}: unknown appliance settings {sorted(unknown)}; known "
                f"settings are {sorted(known)}"
            )
        if data.get("year") is not None:
            data["year"] = int(data["year"])
        for key in ("rated_w", "off_max_w", "running_w"):
            if data.get(key) is not None:
                data[key] = float(data[key])
        return cls(name=name, **data)


# ---------------------------------------------------------------- observations


@dataclass(frozen=True)
class CycleRecord:
    """One complete on/off period of one appliance.

    The unit of observation. Everything above is a mean over a window of these,
    which is why each one carries the ambient temperature it happened at: the
    weather has to be removable afterwards, and that is only possible if it was
    recorded at the time.

    Attributes:
        appliance: which machine.
        started_at / ended_at: the running portion.
        on_s: seconds running.
        off_s: seconds idle *before* this cycle, or None for the first one
            observed. Without it there is no duty cycle and no period, so those
            two metrics are simply absent from that record rather than guessed.
        mean_w: mean draw while running.
        peak_w / peak_a: the startup spike, measured inside
            :data:`SPIKE_WINDOW_S` of the start.
        ambient_c: the temperature the machine was working against.
    """

    appliance: str
    started_at: datetime
    ended_at: datetime
    on_s: float
    off_s: Optional[float]
    mean_w: float
    peak_w: float
    peak_a: Optional[float] = None
    ambient_c: Optional[float] = None

    @property
    def period_s(self) -> Optional[float]:
        if self.off_s is None:
            return None
        return self.on_s + self.off_s

    def metrics(self) -> Dict[str, float]:
        """This cycle's contribution to each metric, omitting what it cannot say."""
        out: Dict[str, float] = {RUNNING_W: self.mean_w, STARTUP_W: self.peak_w}
        if self.peak_a is not None:
            out[STARTUP_A] = self.peak_a
        period = self.period_s
        if period is not None and period > 0.0:
            out[DUTY_CYCLE] = self.on_s / period
            out[CYCLES_PER_HOUR] = 3600.0 / period
        return out

    def as_dict(self) -> Dict[str, Any]:
        return {
            "appliance": self.appliance,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "on_s": round(self.on_s, 3),
            "off_s": None if self.off_s is None else round(self.off_s, 3),
            "mean_w": round(self.mean_w, 3),
            "peak_w": round(self.peak_w, 3),
            "peak_a": None if self.peak_a is None else round(self.peak_a, 4),
            "ambient_c": None if self.ambient_c is None else round(self.ambient_c, 2),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "CycleRecord":
        """Rebuild a record the store's event log handed back."""
        return cls(
            appliance=str(payload["appliance"]),
            started_at=payload["started_at"],
            ended_at=payload["ended_at"],
            on_s=float(payload["on_s"]),
            off_s=None if payload.get("off_s") is None else float(payload["off_s"]),
            mean_w=float(payload["mean_w"]),
            peak_w=float(payload["peak_w"]),
            peak_a=None if payload.get("peak_a") is None else float(payload["peak_a"]),
            ambient_c=(
                None if payload.get("ambient_c") is None else float(payload["ambient_c"])
            ),
        )


# ------------------------------------------------------------------ baseline


@dataclass(frozen=True)
class MetricBaseline:
    """What one metric looked like over the baseline window, and how it moved.

    ``slope_per_c`` is the whole point of this class. When it is present the
    expectation is a line through ambient temperature; when it is absent the
    expectation is a flat mean and the caller has to decide whether the present
    weather is close enough to where it was learned for that to mean anything.

    Attributes:
        metric: which metric.
        mean: flat mean over the window.
        stdev: population standard deviation, for the shape analysis.
        samples: cycles behind it.
        slope_per_c / intercept: the temperature fit, or None if none was
            adopted.
        r_squared: how much of the variance the temperature term explains.
        ambient_mean / ambient_min / ambient_max: where the fit came from.
            Extrapolating past it is refused rather than done quietly.
    """

    metric: str
    mean: float
    stdev: float
    samples: int
    slope_per_c: Optional[float] = None
    intercept: Optional[float] = None
    r_squared: float = 0.0
    ambient_mean: Optional[float] = None
    ambient_min: Optional[float] = None
    ambient_max: Optional[float] = None

    @property
    def normalised(self) -> bool:
        """Whether this metric's expectation adjusts for the ambient."""
        return self.slope_per_c is not None and self.intercept is not None

    def expected(self, ambient_c: Optional[float]) -> float:
        """What this metric should read, at ``ambient_c`` if that is knowable."""
        if not self.normalised or ambient_c is None:
            return self.mean
        assert self.intercept is not None and self.slope_per_c is not None
        return self.intercept + self.slope_per_c * ambient_c

    def in_range(self, ambient_c: Optional[float]) -> bool:
        """Whether the fit may be used at this ambient temperature."""
        if ambient_c is None or self.ambient_min is None or self.ambient_max is None:
            return False
        return (
            self.ambient_min - MAX_EXTRAPOLATION_C
            <= ambient_c
            <= self.ambient_max + MAX_EXTRAPOLATION_C
        )

    def as_dict(self) -> Dict[str, Any]:
        return {
            "metric": self.metric,
            "mean": self.mean,
            "stdev": self.stdev,
            "samples": self.samples,
            "slope_per_c": self.slope_per_c,
            "intercept": self.intercept,
            "r_squared": self.r_squared,
            "ambient_mean": self.ambient_mean,
            "ambient_min": self.ambient_min,
            "ambient_max": self.ambient_max,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "MetricBaseline":
        return cls(
            metric=str(payload["metric"]),
            mean=float(payload["mean"]),
            stdev=float(payload.get("stdev", 0.0)),
            samples=int(payload.get("samples", 0)),
            slope_per_c=(
                None if payload.get("slope_per_c") is None else float(payload["slope_per_c"])
            ),
            intercept=(
                None if payload.get("intercept") is None else float(payload["intercept"])
            ),
            r_squared=float(payload.get("r_squared", 0.0)),
            ambient_mean=(
                None if payload.get("ambient_mean") is None else float(payload["ambient_mean"])
            ),
            ambient_min=(
                None if payload.get("ambient_min") is None else float(payload["ambient_min"])
            ),
            ambient_max=(
                None if payload.get("ambient_max") is None else float(payload["ambient_max"])
            ),
        )


@dataclass(frozen=True)
class Baseline:
    """Everything learned about one appliance over the baseline window."""

    appliance: str
    metrics: Dict[str, MetricBaseline]
    cycles: int
    window_days: float
    span_days: float
    fitted_at: Optional[datetime] = None

    @property
    def usable(self) -> bool:
        return bool(self.metrics) and self.cycles >= MIN_BASELINE_CYCLES

    def as_dict(self) -> Dict[str, Any]:
        return {
            "appliance": self.appliance,
            "metrics": {k: v.as_dict() for k, v in self.metrics.items()},
            "cycles": self.cycles,
            "window_days": self.window_days,
            "span_days": self.span_days,
            "fitted_at": self.fitted_at,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "Baseline":
        fitted = payload.get("fitted_at")
        return cls(
            appliance=str(payload["appliance"]),
            metrics={
                str(key): MetricBaseline.from_dict(value)
                for key, value in (payload.get("metrics") or {}).items()
            },
            cycles=int(payload.get("cycles", 0)),
            window_days=float(payload.get("window_days", BASELINE_WINDOW_DAYS)),
            span_days=float(payload.get("span_days", 0.0)),
            fitted_at=fitted if isinstance(fitted, datetime) else None,
        )


# ----------------------------------------------------------------- judgements


@dataclass(frozen=True)
class Deviation:
    """One metric, compared -- or explicitly not compared.

    ``judged`` is False when the comparison would have been a guess: no
    baseline slope and weather that has moved, or an ambient outside the range
    the line was fitted from. The reason is carried so that a diagnostics page
    can say *why* an appliance is not being watched right now, which is a very
    different statement from "nothing is wrong".
    """

    appliance: str
    metric: str
    judged: bool
    observed: Optional[float] = None
    expected: Optional[float] = None
    fraction: Optional[float] = None
    normalised: bool = False
    ambient_c: Optional[float] = None
    samples: int = 0
    shape: ChangeShape = ChangeShape.UNKNOWN
    reason: str = ""

    @property
    def flagged(self) -> bool:
        """Whether this deviation is worth telling somebody about."""
        return (
            self.judged
            and self.fraction is not None
            and abs(self.fraction) >= DEVIATION_THRESHOLD
        )

    @property
    def direction(self) -> str:
        if self.fraction is None:
            return "unknown"
        return "up" if self.fraction > 0 else "down"

    def reading(self, at: Optional[datetime] = None) -> Reading:
        """The observed figure, always ESTIMATED.

        Nothing here is measured directly: it is a mean over a window of cycles
        compared against a regression. The number is useful and it is not a
        measurement, and both of those have to survive into whatever renders it.
        """
        if self.observed is None:
            return Reading.unknown(at=at)
        return Reading(
            value=self.observed,
            confidence=Confidence.ESTIMATED,
            at=at,
            unit=METRIC_UNITS.get(self.metric) or None,
        )

    def as_dict(self) -> Dict[str, Any]:
        return {
            "appliance": self.appliance,
            "metric": self.metric,
            "judged": self.judged,
            "flagged": self.flagged,
            "observed": None if self.observed is None else round(self.observed, 4),
            "expected": None if self.expected is None else round(self.expected, 4),
            "deviation_pct": (
                None if self.fraction is None else round(self.fraction * 100.0, 1)
            ),
            "unit": METRIC_UNITS.get(self.metric) or None,
            "normalised_for_temperature": self.normalised,
            "ambient_c": None if self.ambient_c is None else round(self.ambient_c, 2),
            "samples": self.samples,
            "shape": self.shape.value,
            "confidence": Confidence.ESTIMATED.value,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class Judgement:
    """The verdict on one appliance at one moment."""

    appliance: str
    at: datetime
    judged: bool
    deviations: Tuple[Deviation, ...] = ()
    reason: str = ""
    ambient_c: Optional[float] = None
    baseline_cycles: int = 0
    recent_cycles: int = 0

    @property
    def flagged(self) -> Tuple[Deviation, ...]:
        return tuple(d for d in self.deviations if d.flagged)

    def dominant(self) -> Optional[Deviation]:
        """The deviation worth naming: the largest, ties broken by metric order."""
        flagged = self.flagged
        if not flagged:
            return None
        return max(
            flagged,
            key=lambda d: (
                abs(d.fraction or 0.0),
                -METRIC_ORDER.index(d.metric) if d.metric in METRIC_ORDER else -99,
            ),
        )

    def as_dict(self) -> Dict[str, Any]:
        return {
            "appliance": self.appliance,
            "at": self.at,
            "judged": self.judged,
            "reason": self.reason,
            "ambient_c": None if self.ambient_c is None else round(self.ambient_c, 2),
            "baseline_cycles": self.baseline_cycles,
            "recent_cycles": self.recent_cycles,
            "deviations": [d.as_dict() for d in self.deviations],
        }


# ------------------------------------------------------------- shape analysis


@dataclass(frozen=True)
class ChangeAnalysis:
    """Which shape the change has, and the evidence for saying so."""

    shape: ChangeShape
    effect: float
    points: int
    flat_sse: float = 0.0
    trend_sse: float = 0.0
    step_sse: float = 0.0
    slope_per_day: Optional[float] = None
    step_at_fraction: Optional[float] = None
    reason: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "shape": self.shape.value,
            "effect": round(self.effect, 5),
            "points": self.points,
            "slope_per_day": (
                None if self.slope_per_day is None else round(self.slope_per_day, 6)
            ),
            "step_at_fraction": (
                None if self.step_at_fraction is None else round(self.step_at_fraction, 3)
            ),
            "explained": (
                None
                if self.flat_sse <= 0.0
                else round(1.0 - min(self.trend_sse, self.step_sse) / self.flat_sse, 3)
            ),
            "reason": self.reason,
        }


def classify_change(
    points: Sequence[Tuple[float, float]],
    *,
    scale: float = 0.0,
    min_points: int = MIN_SHAPE_POINTS,
    threshold: float = DEVIATION_THRESHOLD,
) -> ChangeAnalysis:
    """Decide whether a series drifted (wear) or jumped (a fault).

    Two models are fitted to the same data and compared on sum of squared
    error. Both have exactly two parameters -- a trend has slope and intercept,
    a step has a level before and a level after -- so neither is favoured by
    having more freedom to fit noise, and the comparison needs no penalty term.

    Args:
        points: ``(x, y)`` pairs, x in days, in any order. In this module y is
            the *temperature-normalised residual*, never the raw metric: a heat
            wave is a step change in a fridge's duty cycle, and a classifier
            that had not removed the weather first would call every summer a
            fault.
        scale: the metric's baseline level, used to size the effect. When zero,
            the effect is compared against the data's own spread instead.
        min_points: below this the answer is UNKNOWN. Telling a drift from a
            jump needs enough days for the two to look different.
        threshold: fractional effect below which the change is called STEADY.

    Returns:
        A :class:`ChangeAnalysis`. UNKNOWN and STEADY are real answers, not
        failures: most weeks of most appliances are one or the other.
    """
    ordered = sorted(points, key=lambda p: p[0])
    n = len(ordered)
    if n < min_points:
        return ChangeAnalysis(
            shape=ChangeShape.UNKNOWN,
            effect=0.0,
            points=n,
            reason=f"only {n} daily points; {min_points} are needed to tell a "
            "drift from a jump",
        )

    xs = [p[0] for p in ordered]
    ys = [p[1] for p in ordered]
    mean_y = sum(ys) / n
    flat_sse = sum((y - mean_y) ** 2 for y in ys)

    # ---- trend model: y = a + b x
    mean_x = sum(xs) / n
    sxx = sum((x - mean_x) ** 2 for x in xs)
    sxy = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    slope = 0.0 if sxx <= 0.0 else sxy / sxx
    intercept = mean_y - slope * mean_x
    trend_sse = sum((y - (intercept + slope * x)) ** 2 for x, y in zip(xs, ys))
    span = xs[-1] - xs[0]
    drift = slope * span

    # ---- step model: one level before a split, another after
    best_sse = float("inf")
    best_k = None
    best_delta = 0.0
    for k in range(2, n - 1):
        before = ys[:k]
        after = ys[k:]
        mean_before = sum(before) / len(before)
        mean_after = sum(after) / len(after)
        sse = sum((y - mean_before) ** 2 for y in before) + sum(
            (y - mean_after) ** 2 for y in after
        )
        if sse < best_sse:
            best_sse = sse
            best_k = k
            best_delta = mean_after - mean_before
    if best_k is None:  # pragma: no cover - n >= min_points makes this unreachable
        best_sse, best_delta = flat_sse, 0.0

    # ---- how big does a change have to be to count?
    spread = math.sqrt(flat_sse / n)
    size = abs(scale) * threshold if scale else max(spread * 2.0, 1e-12)

    if flat_sse <= 0.0:
        return ChangeAnalysis(
            shape=ChangeShape.STEADY,
            effect=0.0,
            points=n,
            reason="the series does not move at all",
        )

    explained = 1.0 - min(trend_sse, best_sse) / flat_sse
    if explained < MIN_EXPLAINED:
        return ChangeAnalysis(
            shape=ChangeShape.STEADY,
            effect=0.0,
            points=n,
            flat_sse=flat_sse,
            trend_sse=trend_sse,
            step_sse=best_sse,
            slope_per_day=slope,
            reason="neither a drift nor a jump explains the variation; it is noise",
        )

    step_wins = best_sse < trend_sse * (1.0 - SHAPE_MARGIN)
    trend_wins = trend_sse < best_sse * (1.0 - SHAPE_MARGIN)
    if step_wins:
        shape, effect = ChangeShape.STEP, best_delta
        reason = "flat, then a jump: a fault, or something left on"
    elif trend_wins:
        shape, effect = ChangeShape.CREEP, drift
        reason = "a steady drift over the window: wear"
    else:
        # Both shapes fit about as well. Say so rather than pick: naming a
        # fault is a claim that something happened suddenly, and the caller
        # treats UNKNOWN as wear, which is the quieter of the two.
        shape = ChangeShape.UNKNOWN
        effect = best_delta if abs(best_delta) > abs(drift) else drift
        reason = "a drift and a jump fit the data equally well"

    if abs(effect) < size:
        return ChangeAnalysis(
            shape=ChangeShape.STEADY,
            effect=effect,
            points=n,
            flat_sse=flat_sse,
            trend_sse=trend_sse,
            step_sse=best_sse,
            slope_per_day=slope,
            reason="the change is real but too small to matter",
        )

    return ChangeAnalysis(
        shape=shape,
        effect=effect,
        points=n,
        flat_sse=flat_sse,
        trend_sse=trend_sse,
        step_sse=best_sse,
        slope_per_day=slope,
        step_at_fraction=(
            None if best_k is None or span <= 0.0 else (xs[best_k] - xs[0]) / span
        ),
        reason=reason,
    )


# ------------------------------------------------------------------ the fit


def fit_metric_baseline(
    metric: str, points: Sequence[Tuple[Optional[float], float]]
) -> Optional[MetricBaseline]:
    """Fit one metric's expectation, against ambient temperature where possible.

    Args:
        metric: the metric being fitted.
        points: ``(ambient_c, value)`` pairs. ``ambient_c`` may be None for any
            of them; the temperature term is only fitted when enough of them
            carry one and those span :data:`MIN_TEMP_SPAN_C`.

    Returns:
        A :class:`MetricBaseline`, or None when there is nothing to fit.

    The slope is adopted only when it explains at least :data:`MIN_TEMP_R2` of
    the variance. A line fitted through noise is worse than no line: it would
    move the expectation confidently in whichever direction the noise leaned,
    and confidence is exactly what a false alert is made of.
    """
    values = [value for _t, value in points]
    n = len(values)
    if n == 0:
        return None
    mean = sum(values) / n
    variance = sum((v - mean) ** 2 for v in values) / n
    stdev = math.sqrt(variance)

    warm = [(t, v) for t, v in points if t is not None]
    ambient_mean: Optional[float] = None
    ambient_min: Optional[float] = None
    ambient_max: Optional[float] = None
    slope: Optional[float] = None
    intercept: Optional[float] = None
    r_squared = 0.0

    if warm:
        temps = [t for t, _v in warm]
        ambient_mean = sum(temps) / len(temps)
        ambient_min = min(temps)
        ambient_max = max(temps)
        span = ambient_max - ambient_min
        if len(warm) >= MIN_BASELINE_CYCLES and span >= MIN_TEMP_SPAN_C:
            warm_values = [v for _t, v in warm]
            mean_v = sum(warm_values) / len(warm_values)
            sxx = sum((t - ambient_mean) ** 2 for t in temps)
            sxy = sum(
                (t - ambient_mean) * (v - mean_v) for t, v in warm
            )
            if sxx > 0.0:
                candidate_slope = sxy / sxx
                candidate_intercept = mean_v - candidate_slope * ambient_mean
                sse = sum(
                    (v - (candidate_intercept + candidate_slope * t)) ** 2
                    for t, v in warm
                )
                sst = sum((v - mean_v) ** 2 for v in warm_values)
                r_squared = 0.0 if sst <= 0.0 else 1.0 - sse / sst
                if r_squared >= MIN_TEMP_R2:
                    slope = candidate_slope
                    intercept = candidate_intercept

    return MetricBaseline(
        metric=metric,
        mean=mean,
        stdev=stdev,
        samples=n,
        slope_per_c=slope,
        intercept=intercept,
        r_squared=r_squared,
        ambient_mean=ambient_mean,
        ambient_min=ambient_min,
        ambient_max=ambient_max,
    )


# -------------------------------------------------------------- cycle tracker


def _finite(value: Any) -> Optional[float]:
    """A real number from a device state, or None.

    ``sim.esphome_api.UNAVAILABLE`` raises on ``__float__`` by design, so the
    TypeError branch is the sentinel arriving rather than an unexpected
    condition. Booleans are refused: a relay's ``True`` is not one watt.
    """
    if value is None or isinstance(value, (bool, str)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


@dataclass
class _Tracker:
    """Turns a stream of power readings into completed cycles.

    Deliberately a state machine over *measurements* rather than over commanded
    states. What the hub told a relay to do is not evidence that a compressor
    ran; the meter is.
    """

    appliance: str
    running: bool = False
    started_at: Optional[datetime] = None
    last_at: Optional[datetime] = None
    last_w: float = 0.0
    energy_ws: float = 0.0
    peak_w: float = 0.0
    peak_a: Optional[float] = None
    ambient_sum: float = 0.0
    ambient_n: int = 0
    last_end_at: Optional[datetime] = None
    #: Cycles abandoned because the hub stopped watching mid-run. Surfaced in
    #: the snapshot: a baseline built from half the cycles is a baseline whose
    #: gaps somebody should be able to see.
    dropped: int = 0

    def observe(
        self,
        watts: Optional[float],
        amps: Optional[float],
        ambient_c: Optional[float],
        at: datetime,
        appliance: Appliance,
        max_gap_s: float = MAX_SAMPLE_GAP_S,
    ) -> Optional[CycleRecord]:
        """Fold in one reading. Returns a record when a cycle just closed."""
        if watts is None:
            # An unreadable meter says nothing. It is not a zero, and treating
            # it as one would end a cycle that is still running.
            return None

        gap = None if self.last_at is None else (at - self.last_at).total_seconds()
        if gap is not None and gap < 0.0:
            return None  # a clock that went backwards; ignore the sample
        if gap is not None and gap > max_gap_s:
            if self.running:
                self.dropped += 1
            self._reset()
            # The idle period is unknown too, so the next cycle gets no duty
            # cycle rather than one measured across a hole.
            self.last_end_at = None

        if self.running and self.last_at is not None and gap is not None:
            self.energy_ws += self.last_w * gap
            if ambient_c is not None:
                self.ambient_sum += ambient_c
                self.ambient_n += 1
            if (at - (self.started_at or at)).total_seconds() <= SPIKE_WINDOW_S:
                self.peak_w = max(self.peak_w, watts)
                if amps is not None:
                    self.peak_a = amps if self.peak_a is None else max(self.peak_a, amps)

        record: Optional[CycleRecord] = None
        if not self.running and watts > appliance.running_w:
            self._start(at, watts, amps, ambient_c)
        elif self.running and watts <= appliance.off_max_w:
            record = self._close(at)

        self.last_at = at
        self.last_w = watts
        return record

    def _start(
        self,
        at: datetime,
        watts: float,
        amps: Optional[float],
        ambient_c: Optional[float],
    ) -> None:
        self.running = True
        self.started_at = at
        self.energy_ws = 0.0
        self.peak_w = watts
        self.peak_a = amps
        self.ambient_sum = 0.0 if ambient_c is None else ambient_c
        self.ambient_n = 0 if ambient_c is None else 1

    def _close(self, at: datetime) -> Optional[CycleRecord]:
        started = self.started_at
        self.running = False
        self.started_at = None
        if started is None:  # pragma: no cover - running implies started_at
            return None
        on_s = (at - started).total_seconds()
        previous_end = self.last_end_at
        self.last_end_at = at
        if on_s <= 0.0:
            return None
        off_s = (
            None if previous_end is None else max(0.0, (started - previous_end).total_seconds())
        )
        record = CycleRecord(
            appliance=self.appliance,
            started_at=started,
            ended_at=at,
            on_s=on_s,
            off_s=off_s,
            mean_w=self.energy_ws / on_s if on_s > 0.0 else self.last_w,
            peak_w=self.peak_w,
            peak_a=self.peak_a,
            ambient_c=None if self.ambient_n == 0 else self.ambient_sum / self.ambient_n,
        )
        self.energy_ws = 0.0
        return record

    def _reset(self) -> None:
        self.running = False
        self.started_at = None
        self.energy_ws = 0.0
        self.peak_w = 0.0
        self.peak_a = None
        self.ambient_sum = 0.0
        self.ambient_n = 0


# ------------------------------------------------------------------ the module


class VitalsModule:
    """Appliance health monitoring, as an agent module.

    Registered like any other::

        agent.register("vitals", VitalsModule.from_config(config))

    Reads meters over the API. Raises alerts through ``agent.raise_alert``, so
    everything it says is subject to the notification policy, and commands
    nothing.

    Args:
        appliances: the machines to watch.
        outdoor_temperature_entity: site-wide ambient sensor, used for any
            appliance without a room sensor of its own.
        tick_s: polling period. Pushes drive the cycle detection; the poll is
            what notices an appliance that has been sitting at a constant
            value for an hour. ``0`` disables it.
        evaluate_every_s: how often every appliance is judged.
        refit_every_s: how often the baselines are refitted.
        baseline_window_days / recent_window_days: the two windows.
        threshold: deviation worth reporting.
        alert_cooldown_s: minimum gap between alerts of the same shape about the
            same appliance.
        typical_monthly_units: units assumed when pricing a change and the
            tariff module has no usable projection.
    """

    #: Injected by ``agent.register``.
    agent: Any = None

    def __init__(
        self,
        appliances: Iterable[Appliance] = (),
        *,
        outdoor_temperature_entity: Optional[str] = None,
        tick_s: float = DEFAULT_TICK_S,
        evaluate_every_s: float = DEFAULT_EVALUATE_EVERY_S,
        refit_every_s: float = DEFAULT_REFIT_EVERY_S,
        baseline_window_days: float = BASELINE_WINDOW_DAYS,
        recent_window_days: float = RECENT_WINDOW_DAYS,
        threshold: float = DEVIATION_THRESHOLD,
        alert_cooldown_s: float = DEFAULT_ALERT_COOLDOWN_S,
        max_gap_s: float = MAX_SAMPLE_GAP_S,
        max_records: int = DEFAULT_MAX_RECORDS,
        typical_monthly_units: int = DEFAULT_TYPICAL_MONTHLY_UNITS,
        order: TariffOrder = CURRENT_ORDER,
        cycle: CycleType = CycleType.MONTHLY,
    ) -> None:
        self.appliances: Dict[str, Appliance] = {}
        for appliance in appliances:
            if appliance.name in self.appliances:
                raise VitalsConfigurationError(
                    f"duplicate appliance {appliance.name!r}"
                )
            self.appliances[appliance.name] = appliance

        self.outdoor_temperature_entity = outdoor_temperature_entity
        self.tick_s = float(tick_s)
        self.evaluate_every_s = float(evaluate_every_s)
        self.refit_every_s = float(refit_every_s)
        self.baseline_window_days = float(baseline_window_days)
        self.recent_window_days = float(recent_window_days)
        self.threshold = float(threshold)
        self.alert_cooldown_s = float(alert_cooldown_s)
        self.max_gap_s = float(max_gap_s)
        self.max_records = int(max_records)
        self.typical_monthly_units = int(typical_monthly_units)
        self.order = order
        self.cycle = cycle

        self._records: Dict[str, Deque[CycleRecord]] = {
            name: deque(maxlen=self.max_records) for name in self.appliances
        }
        self._trackers: Dict[str, _Tracker] = {
            name: _Tracker(appliance=name) for name in self.appliances
        }
        self._baselines: Dict[str, Baseline] = {}
        self._last_alert: Dict[Tuple[str, str], datetime] = {}
        self._handles: List[Any] = []
        self._watched: Dict[str, List[str]] = {}
        #: Judgements from the last evaluation, for the app.
        self.judgements: Dict[str, Judgement] = {}

    # -------------------------------------------------------------- assembly

    @classmethod
    def from_config(cls, config: Mapping[str, Any], **kwargs: Any) -> "VitalsModule":
        """Build from a site config.

        The shape, which is the hub's own::

            vitals:
              outdoor_temperature_entity: presence_outdoor.temperature
              tick_s: 60
              appliances:
                fridge:
                  power_entity: sw_kitchen.meter_power
                  current_entity: sw_kitchen.meter_current
                  ambient_entity: presence_living.temperature
                  appliance_class: refrigerator
                  room: kitchen
                  make: LG
                  model: GL-D201ASPY
                  year: 2019
                  rated_w: 130
        """
        section: Mapping[str, Any] = dict(config.get("vitals") or {})
        appliances = [
            Appliance.from_mapping(name, spec)
            for name, spec in (section.get("appliances") or {}).items()
        ]
        if section.get("outdoor_temperature_entity"):
            kwargs.setdefault(
                "outdoor_temperature_entity",
                str(section["outdoor_temperature_entity"]),
            )
        for key in (
            "tick_s",
            "evaluate_every_s",
            "refit_every_s",
            "baseline_window_days",
            "recent_window_days",
            "threshold",
            "alert_cooldown_s",
            "max_gap_s",
        ):
            if section.get(key) is not None:
                kwargs.setdefault(key, float(section[key]))
        if section.get("typical_monthly_units") is not None:
            kwargs.setdefault(
                "typical_monthly_units", int(section["typical_monthly_units"])
            )
        return cls(appliances, **kwargs)

    # ------------------------------------------------------- module protocol

    def start(self) -> None:
        """Reload history and baselines, then arm the timers."""
        if self.agent is None:
            return
        self._rebuild_watch_set()
        self._restore()
        now = self._now()
        if self.tick_s > 0.0:
            self._handles.append(self.agent.every(self.tick_s, self.tick, name="vitals"))
        if self.refit_every_s > 0.0:
            self._handles.append(
                self.agent.every(self.refit_every_s, self.refit, name="vitals-refit")
            )
        if self.evaluate_every_s > 0.0:
            self._handles.append(
                self.agent.every(
                    self.evaluate_every_s, self.evaluate_all, name="vitals-evaluate"
                )
            )
        self.refit(now=now)
        self.tick()

    def stop(self) -> None:
        """Cancel the timers. Learned baselines stay on disk."""
        clock = getattr(self.agent, "clock", None)
        if clock is not None:
            for handle in self._handles:
                clock.cancel(handle)
        self._handles.clear()

    def on_state(self, key: str, value: Any) -> None:
        """A meter pushed a reading. Cycle detection runs off these.

        The push is what catches a startup spike: an inrush lasts a fraction of
        a second and a sixty-second poll would never see one.
        """
        for name in self._watched.get(key, ()):
            self._observe(self.appliances[name], self._now())

    def tick(self) -> None:
        """Poll every appliance.

        Polling as well as listening is not belt-and-braces. ESPHome only
        publishes on change, so an appliance sitting at a steady 120 W produces
        no messages at all -- and a cycle that started before the hub rebooted
        would otherwise never be seen to end.
        """
        if self.agent is None:
            return
        now = self._now()
        for appliance in self.appliances.values():
            self._observe(appliance, now)

    # -------------------------------------------------------- observation

    def _observe(self, appliance: Appliance, at: datetime) -> Optional[CycleRecord]:
        tracker = self._trackers[appliance.name]
        record = tracker.observe(
            _finite(self._state(appliance.power_entity)),
            _finite(self._state(appliance.current_entity)),
            self.ambient_for(appliance),
            at,
            appliance,
            self.max_gap_s,
        )
        if record is not None:
            self._store_record(record)
        return record

    def _store_record(self, record: CycleRecord) -> None:
        self._records[record.appliance].append(record)
        store = self._store()
        if store is not None and hasattr(store, "log_event"):
            store.log_event(CYCLE_EVENT, record.ended_at, **record.as_dict())

    def ambient_for(self, appliance: Appliance) -> Optional[float]:
        """The temperature this appliance is working against, if it is knowable.

        The room's own sensor first, the site's outdoor sensor second, None
        third. None is a real answer and it changes what may be judged; it is
        never replaced with an assumed 30 C.
        """
        if appliance.ambient_entity:
            value = _finite(self._state(appliance.ambient_entity))
            if value is not None:
                return value
        if self.outdoor_temperature_entity:
            return _finite(self._state(self.outdoor_temperature_entity))
        return None

    def records(
        self,
        appliance: str,
        since: Optional[datetime] = None,
        until: Optional[datetime] = None,
    ) -> List[CycleRecord]:
        """Completed cycles for one appliance in a window, oldest first."""
        out = []
        for record in self._records.get(appliance, ()):
            if since is not None and record.ended_at < since:
                continue
            if until is not None and record.ended_at > until:
                continue
            out.append(record)
        return out

    # ----------------------------------------------------------- the baseline

    def refit(self, now: Optional[datetime] = None) -> Dict[str, Baseline]:
        """Refit every appliance's baseline from the rolling window.

        The window ends :data:`RECENT_WINDOW_DAYS` before now. Excluding the
        days being judged is what stops a rolling mean absorbing the very fault
        it is supposed to find: a duty cycle that steps up on Tuesday would,
        inside a window that included Tuesday, raise the expectation a little
        every day until the alert quietly went away.
        """
        at = now or self._now()
        for name in self.appliances:
            baseline = self.fit(name, at)
            if baseline is not None:
                self._baselines[name] = baseline
                self._persist_baseline(baseline)
        return dict(self._baselines)

    def fit(self, appliance: str, now: Optional[datetime] = None) -> Optional[Baseline]:
        """Fit one appliance's baseline, or None when there is not enough history."""
        at = now or self._now()
        end = at - timedelta(days=self.recent_window_days)
        start = at - timedelta(days=self.baseline_window_days)
        history = self.records(appliance, since=start, until=end)
        if len(history) < MIN_BASELINE_CYCLES:
            return None
        span_days = (
            history[-1].ended_at - history[0].ended_at
        ).total_seconds() / 86400.0
        if span_days < MIN_BASELINE_DAYS:
            return None

        columns: Dict[str, List[Tuple[Optional[float], float]]] = {}
        for record in history:
            for metric, value in record.metrics().items():
                columns.setdefault(metric, []).append((record.ambient_c, value))

        metrics: Dict[str, MetricBaseline] = {}
        for metric in METRIC_ORDER:
            points = columns.get(metric)
            if not points:
                continue
            fitted = fit_metric_baseline(metric, points)
            if fitted is not None:
                metrics[metric] = fitted
        if not metrics:
            return None
        return Baseline(
            appliance=appliance,
            metrics=metrics,
            cycles=len(history),
            window_days=self.baseline_window_days,
            span_days=span_days,
            fitted_at=at,
        )

    def baseline(self, appliance: str) -> Optional[Baseline]:
        """The learned baseline for one appliance, or None."""
        return self._baselines.get(appliance)

    # ------------------------------------------------------------ judgement

    def evaluate(self, appliance: str, now: Optional[datetime] = None) -> Judgement:
        """Compare one appliance's recent behaviour against its baseline.

        Every comparison is against the expectation *at the ambient temperature
        of the cycle being judged*, not against a flat mean. Where that cannot
        be done honestly the metric comes back ``judged=False`` with a reason
        rather than compared anyway.
        """
        at = now or self._now()
        config = self.appliances.get(appliance)
        if config is None:
            raise KeyError(
                f"no appliance {appliance!r}; have {sorted(self.appliances)}"
            )
        baseline = self._baselines.get(appliance)
        recent = self.records(
            appliance, since=at - timedelta(days=self.recent_window_days)
        )
        ambient = self.ambient_for(config)

        if baseline is None or not baseline.usable:
            return Judgement(
                appliance=appliance,
                at=at,
                judged=False,
                reason="no baseline yet: this appliance has not been watched for "
                f"{MIN_BASELINE_DAYS:.0f} days",
                ambient_c=ambient,
                recent_cycles=len(recent),
            )
        if len(recent) < MIN_RECENT_CYCLES:
            return Judgement(
                appliance=appliance,
                at=at,
                judged=False,
                reason=f"only {len(recent)} cycles in the last "
                f"{self.recent_window_days:.0f} days; too few to judge",
                ambient_c=ambient,
                baseline_cycles=baseline.cycles,
                recent_cycles=len(recent),
            )

        deviations: List[Deviation] = []
        for metric in METRIC_ORDER:
            metric_baseline = baseline.metrics.get(metric)
            if metric_baseline is None:
                continue
            deviations.append(
                self._compare(config, metric, metric_baseline, recent, ambient)
            )
        return Judgement(
            appliance=appliance,
            at=at,
            judged=True,
            deviations=tuple(deviations),
            ambient_c=ambient,
            baseline_cycles=baseline.cycles,
            recent_cycles=len(recent),
        )

    def _compare(
        self,
        appliance: Appliance,
        metric: str,
        baseline: MetricBaseline,
        recent: Sequence[CycleRecord],
        ambient_now: Optional[float],
    ) -> Deviation:
        """One metric, judged or explicitly declined."""
        observations = [
            (record.ambient_c, record.metrics()[metric])
            for record in recent
            if metric in record.metrics()
        ]
        if len(observations) < MIN_RECENT_CYCLES:
            return Deviation(
                appliance=appliance.name,
                metric=metric,
                judged=False,
                samples=len(observations),
                ambient_c=ambient_now,
                reason=f"only {len(observations)} recent cycles reported {metric}",
            )

        temps = [t for t, _v in observations if t is not None]
        recent_ambient = sum(temps) / len(temps) if temps else ambient_now
        sensitive = appliance.weather_driven and metric in TEMPERATURE_SENSITIVE_METRICS

        if sensitive:
            if baseline.normalised:
                if not baseline.in_range(recent_ambient):
                    return Deviation(
                        appliance=appliance.name,
                        metric=metric,
                        judged=False,
                        samples=len(observations),
                        ambient_c=recent_ambient,
                        normalised=True,
                        reason=(
                            f"{_temp(recent_ambient)} is outside the "
                            f"{_temp(baseline.ambient_min)}-{_temp(baseline.ambient_max)} "
                            "range this appliance was learned over; the "
                            "temperature correction would be an extrapolation"
                        ),
                    )
            else:
                drift = (
                    None
                    if recent_ambient is None or baseline.ambient_mean is None
                    else abs(recent_ambient - baseline.ambient_mean)
                )
                if drift is None or drift > MAX_UNMODELLED_TEMP_DELTA_C:
                    return Deviation(
                        appliance=appliance.name,
                        metric=metric,
                        judged=False,
                        samples=len(observations),
                        ambient_c=recent_ambient,
                        reason=(
                            "the baseline has no temperature correction for this "
                            "metric and the weather has moved"
                            + (
                                ""
                                if drift is None
                                else f" by {drift:.1f} C since it was learned"
                            )
                            + "; a comparison would be a comparison against the season"
                        ),
                    )

        observed = sum(value for _t, value in observations) / len(observations)
        expected = sum(
            baseline.expected(t if t is not None else recent_ambient)
            for t, _v in observations
        ) / len(observations)
        if abs(expected) < 1e-9:
            return Deviation(
                appliance=appliance.name,
                metric=metric,
                judged=False,
                observed=observed,
                expected=expected,
                samples=len(observations),
                ambient_c=recent_ambient,
                reason="the baseline for this metric is zero; a percentage "
                "against it would be meaningless",
            )

        fraction = (observed - expected) / abs(expected)
        shape = ChangeShape.UNKNOWN
        if abs(fraction) >= self.threshold:
            shape = self.shape_of(appliance.name, metric).shape
        return Deviation(
            appliance=appliance.name,
            metric=metric,
            judged=True,
            observed=observed,
            expected=expected,
            fraction=fraction,
            normalised=baseline.normalised,
            ambient_c=recent_ambient,
            samples=len(observations),
            shape=shape,
        )

    def shape_of(
        self, appliance: str, metric: str, now: Optional[datetime] = None
    ) -> ChangeAnalysis:
        """Whether this metric crept or stepped, over the whole window.

        Runs on daily means of the *temperature-normalised residual*. Daily,
        because per-cycle noise swamps a two-percent-a-week drift; normalised,
        because a heat wave is a step and a classifier that had not removed the
        weather would call every May a fault.
        """
        at = now or self._now()
        baseline = self._baselines.get(appliance)
        if baseline is None:
            return ChangeAnalysis(
                shape=ChangeShape.UNKNOWN, effect=0.0, points=0, reason="no baseline"
            )
        metric_baseline = baseline.metrics.get(metric)
        if metric_baseline is None:
            return ChangeAnalysis(
                shape=ChangeShape.UNKNOWN,
                effect=0.0,
                points=0,
                reason=f"no baseline for {metric}",
            )
        start = at - timedelta(days=self.baseline_window_days)
        history = self.records(appliance, since=start)

        buckets: Dict[int, List[float]] = {}
        for record in history:
            values = record.metrics()
            if metric not in values:
                continue
            day = int((record.ended_at - start).total_seconds() // 86400)
            residual = values[metric] - metric_baseline.expected(record.ambient_c)
            buckets.setdefault(day, []).append(residual)
        points = [
            (float(day), sum(values) / len(values))
            for day, values in sorted(buckets.items())
        ]
        return classify_change(points, scale=metric_baseline.mean, threshold=self.threshold)

    # ---------------------------------------------------------- class norms

    def class_comparison(self, appliance: str) -> List[Deviation]:
        """Compare against the class, not against the appliance's own history.

        This is what the registry buys: a 2019 fridge drawing 210 W while
        running is drawing far more than its class does, and that is knowable on
        day one instead of after a fortnight.

        It never raises an alert. A class norm is a broad prior over a market
        and knows nothing about this kitchen, this door, or what is in the
        machine; an alert from one would be an alert about our statistics. It is
        surfaced in :meth:`report`, labelled ESTIMATED, and left there.
        """
        config = self.appliances[appliance]
        norm = config.norm
        out: List[Deviation] = []
        if norm is None:
            return out
        recent = self.records(
            appliance, since=self._now() - timedelta(days=self.baseline_window_days)
        )
        if not recent:
            return out

        def _mean(metric: str) -> Optional[float]:
            values = [
                r.metrics()[metric] for r in recent if metric in r.metrics()
            ]
            return sum(values) / len(values) if values else None

        expectations: Dict[str, Optional[float]] = {
            DUTY_CYCLE: norm.duty_cycle,
            CYCLES_PER_HOUR: norm.cycles_per_hour,
            RUNNING_W: (
                None
                if norm.running_fraction_of_rated is None or config.rated_w is None
                else norm.running_fraction_of_rated * config.rated_w
            ),
        }
        running_mean = _mean(RUNNING_W)
        if norm.startup_multiple is not None and running_mean:
            expectations[STARTUP_W] = norm.startup_multiple * running_mean

        for metric in METRIC_ORDER:
            expected = expectations.get(metric)
            observed = _mean(metric)
            if expected is None or observed is None or abs(expected) < 1e-9:
                continue
            fraction = (observed - expected) / abs(expected)
            out.append(
                Deviation(
                    appliance=appliance,
                    metric=metric,
                    # Judged in the sense that a comparison was possible; the
                    # `flagged` threshold below is the class's own tolerance,
                    # which is far wider than an appliance's own history.
                    judged=abs(fraction) >= norm.tolerance,
                    observed=observed,
                    expected=expected,
                    fraction=fraction,
                    samples=len(recent),
                    reason=(
                        f"compared against the {norm.name} class norm, which is "
                        "a broad prior and never raises an alert on its own"
                    ),
                )
            )
        return out

    # --------------------------------------------------------------- alerting

    def evaluate_all(self, now: Optional[datetime] = None) -> List[Judgement]:
        """Judge every appliance and raise what is worth raising."""
        if self.agent is None:
            return []
        at = now or self._now()
        out: List[Judgement] = []
        for name in self.appliances:
            judgement = self.evaluate(name, at)
            self.judgements[name] = judgement
            out.append(judgement)
            dominant = judgement.dominant()
            if dominant is not None:
                self._raise(name, judgement, dominant, at)
        return out

    def _raise(
        self,
        appliance: str,
        judgement: Judgement,
        deviation: Deviation,
        at: datetime,
    ) -> None:
        """Raise one alert about one appliance, if we have not just done so."""
        shape = deviation.shape
        step = shape is ChangeShape.STEP
        alert_type = APPLIANCE_STEP if step else APPLIANCE_WEAR
        key = (appliance, alert_type)
        last = self._last_alert.get(key)
        if last is not None and (at - last).total_seconds() < self.alert_cooldown_s:
            return
        self._last_alert[key] = at

        config = self.appliances[appliance]
        analysis = self.shape_of(appliance, deviation.metric, now=at)
        rupees_value = self._monthly_rupees(appliance, judgement, at)
        detail: Dict[str, Any] = {
            # The dismissable class is per appliance and per shape. A customer
            # saying "I know, the fridge is old" has not said anything about the
            # geyser, and must not be taken to have.
            "class": f"{alert_type}:{appliance}",
            "appliance": appliance,
            "make": config.make,
            "model": config.model,
            "year": config.year,
            "room": config.room,
            "metric": deviation.metric,
            "shape": shape.value,
            "analysis": analysis.as_dict(),
            "confidence": Confidence.ESTIMATED.value,
            "deviation": deviation.as_dict(),
            "baseline_cycles": judgement.baseline_cycles,
            "recent_cycles": judgement.recent_cycles,
            "normalised_for_temperature": deviation.normalised,
            "ambient_c": (
                None if deviation.ambient_c is None else round(deviation.ambient_c, 1)
            ),
        }
        alert = Alert(
            type=alert_type,
            # Never SAFETY. A step change costs money today, so it is
            # FINANCIAL and the customer's own rupee threshold decides whether
            # it is worth interrupting them for. Wear stays INFORMATIONAL even
            # though it carries a rupee figure: the figure belongs in the
            # report, but nothing about a perishing door seal is different
            # today than it was yesterday, so it never interrupts anybody.
            tier=AlertTier.FINANCIAL if step else AlertTier.INFORMATIONAL,
            message=self._message(config, deviation, shape, rupees_value),
            at=at,
            room=config.room,
            rupees=rupees_value,
            detail=detail,
        )
        self._log_event(DEVIATION_EVENT, at, **{
            "appliance": appliance,
            "metric": deviation.metric,
            "shape": shape.value,
            "deviation_pct": (
                None if deviation.fraction is None else round(deviation.fraction * 100.0, 1)
            ),
            "rupees": rupees_value,
        })
        self.agent.raise_alert(alert)

    def _message(
        self,
        config: Appliance,
        deviation: Deviation,
        shape: ChangeShape,
        rupees_value: Optional[float],
    ) -> str:
        """Plain language, with the temperature caveat stated where it applies."""
        percent = abs((deviation.fraction or 0.0) * 100.0)
        phrase = METRIC_PHRASE.get(deviation.metric, "has changed")
        if (deviation.fraction or 0.0) < 0:
            phrase = phrase.replace("more", "less").replace("larger", "smaller")
        head = f"{config.title} {phrase}: about {percent:.0f}% "
        head += "above" if (deviation.fraction or 0.0) > 0 else "below"
        head += " what it has been doing"
        if deviation.normalised:
            head += " at this temperature"
        head += "."
        if shape is ChangeShape.STEP:
            head += (
                " It changed suddenly rather than drifting, which usually means "
                "a fault or something left switched on."
            )
        else:
            head += (
                " It has drifted gradually over the last few weeks, which usually "
                "means wear rather than a fault."
            )
        if rupees_value is not None:
            head += f" At this rate it adds about Rs {rupees_value:.0f} a month (estimated)."
        return head

    def _monthly_rupees(
        self, appliance: str, judgement: Judgement, at: datetime
    ) -> Optional[float]:
        """Extra rupees a month at the present behaviour, or None.

        None whenever the arithmetic would be a guess: no duty cycle, no
        running watts, or a change that saves energy rather than costing it.
        Priced at the *marginal* rate on top of the household's projected
        consumption, because under a telescopic tariff the last unit of the
        month is not the price of the average one.
        """
        duty = _by_metric(judgement, DUTY_CYCLE)
        watts = _by_metric(judgement, RUNNING_W)
        if duty is None or watts is None:
            return None
        if (
            duty.observed is None
            or duty.expected is None
            or watts.observed is None
            or watts.expected is None
        ):
            return None
        observed_kwh = duty.observed * watts.observed * 24.0 * 30.0 / 1000.0
        expected_kwh = duty.expected * watts.expected * 24.0 * 30.0 / 1000.0
        extra = observed_kwh - expected_kwh
        units = int(round(extra))
        if units <= 0:
            return None
        base = self._base_units()
        charge = energy_charge(base + units, self.order, self.cycle) - energy_charge(
            base, self.order, self.cycle
        )
        return float(rupees(charge))

    def _base_units(self) -> int:
        """Units the household is heading for this cycle, for marginal pricing."""
        modules = getattr(self.agent, "modules", None) or {}
        tariff = modules.get("tariff")
        projection = getattr(tariff, "projection", None)
        if projection is not None:
            try:
                result = projection()
            except Exception:  # pragma: no cover - a tariff fault must not block vitals
                result = None
            if result is not None and getattr(result, "usable", False):
                return max(0, int(round(result.projected_units)))
        return self.typical_monthly_units

    # ------------------------------------------------------------ rebaseline

    def rebaseline(self, alert_class_name: str, reason: str) -> bool:
        """Throw away what was learned, because the customer said it was wrong.

        The hook ``notify.dismiss`` calls. A customer dismissing "the fridge is
        drawing more than it used to" with "we replaced the fridge" has just
        told us the baseline describes a machine that is no longer in the
        house; keeping it would mean re-deriving the same alert from the same
        stale history every week.

        Args:
            alert_class_name: ``"appliance_wear:fridge"``, or a bare alert type
                to rebaseline every appliance that raises it.
            reason: the customer's words, recorded in the event log.

        Returns:
            Whether anything was rebaselined.
        """
        text = str(alert_class_name)
        head, _, scope = text.partition(":")
        if head not in (APPLIANCE_WEAR, APPLIANCE_STEP):
            return False
        targets = (
            [scope] if scope and scope in self.appliances else list(self.appliances)
        )
        acted = False
        for name in targets:
            acted = self.forget(name, reason=reason) or acted
        return acted

    def forget(self, appliance: str, *, reason: str = "") -> bool:
        """Discard one appliance's baseline and history, and start again.

        Both halves matter. Dropping the baseline while keeping four weeks of
        the old machine's cycles would refit the very same baseline within a
        day, and the customer would be told the same thing again on Tuesday.
        """
        if appliance not in self.appliances:
            return False
        now = self._now() if self.agent is not None else None
        self._baselines.pop(appliance, None)
        self._records[appliance].clear()
        self._trackers[appliance] = _Tracker(appliance=appliance)
        self._last_alert = {
            key: value for key, value in self._last_alert.items() if key[0] != appliance
        }
        self.judgements.pop(appliance, None)
        store = self._store()
        if store is not None:
            if hasattr(store, "put_baseline"):
                # An empty baseline rather than a deletion: "we deliberately
                # know nothing about this appliance as of now" is a different
                # state from "nobody has ever looked", and a support call needs
                # to be able to tell them apart.
                store.put_baseline(appliance, {"rebaselined": True, "reason": reason}, at=now)
            if now is not None:
                self._log_event(REBASELINE_EVENT, now, appliance=appliance, reason=reason)
        return True

    # ------------------------------------------------------------- reporting

    def report(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        """Everything the app shows about appliance health.

        Every figure carries its confidence and every appliance that is *not*
        being judged says why, because "nothing wrong" and "not watching" look
        identical on a screen and are not the same thing at all.
        """
        at = now or self._now()
        appliances: Dict[str, Any] = {}
        for name, config in self.appliances.items():
            judgement = self.judgements.get(name) or self.evaluate(name, at)
            baseline = self._baselines.get(name)
            appliances[name] = {
                "name": name,
                "label": config.title,
                "registry": {
                    "make": config.make,
                    "model": config.model,
                    "year": config.year,
                    "rated_w": config.rated_w,
                    "class": config.appliance_class or None,
                },
                "room": config.room,
                "cycles_held": len(self._records.get(name, ())),
                "cycles_dropped": self._trackers[name].dropped,
                "ambient_c": self.ambient_for(config),
                "temperature_sensitive": config.weather_driven,
                "baseline": None if baseline is None else baseline.as_dict(),
                "judgement": judgement.as_dict(),
                "class_comparison": [d.as_dict() for d in self.class_comparison(name)],
            }
        return {
            "at": at,
            "threshold_pct": round(self.threshold * 100.0, 1),
            "baseline_window_days": self.baseline_window_days,
            "recent_window_days": self.recent_window_days,
            "confidence": Confidence.ESTIMATED.value,
            "disclosure": (
                "Appliance figures are estimates: they are means over a window of "
                "measured cycles, compared against a line fitted to this "
                "appliance's own history at the temperature it was working at."
            ),
            "appliances": appliances,
        }

    def snapshot(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        """Compact status for a diagnostics page."""
        at = now or self._now()
        return {
            "at": at,
            "appliances": {
                name: {
                    "cycles": len(self._records.get(name, ())),
                    "running": self._trackers[name].running,
                    "has_baseline": name in self._baselines,
                    "flagged": [
                        d.metric
                        for d in (self.judgements.get(name).flagged
                                  if self.judgements.get(name) else ())
                    ],
                }
                for name in self.appliances
            },
        }

    # -------------------------------------------------------------- plumbing

    def _rebuild_watch_set(self) -> None:
        """Map each watched entity to the appliances that care about it."""
        watched: Dict[str, List[str]] = {}
        for name, appliance in self.appliances.items():
            for entity in (appliance.power_entity, appliance.current_entity):
                if entity:
                    watched.setdefault(entity, []).append(name)
        self._watched = watched

    def _restore(self) -> None:
        """Reload cycle history and baselines from the store.

        A hub that lost four weeks of baseline every time it rebooted would
        never judge anything: it takes a fortnight to earn an opinion, and
        firmware updates happen more often than that.
        """
        store = self._store()
        if store is None:
            return
        now = self._now()
        since = now - timedelta(days=self.baseline_window_days)
        if hasattr(store, "events"):
            for payload in store.events(CYCLE_EVENT, since=since):
                name = payload.get("appliance")
                if name not in self._records:
                    continue
                try:
                    self._records[name].append(CycleRecord.from_dict(payload))
                except (KeyError, TypeError, ValueError):  # pragma: no cover
                    _LOG.warning("ignoring unreadable cycle record for %s", name)
        if hasattr(store, "get_baseline"):
            for name in self.appliances:
                payload = store.get_baseline(name)
                if not payload or payload.get("rebaselined"):
                    continue
                try:
                    self._baselines[name] = Baseline.from_dict(payload)
                except (KeyError, TypeError, ValueError):  # pragma: no cover
                    _LOG.warning("ignoring unreadable baseline for %s", name)

    def _persist_baseline(self, baseline: Baseline) -> None:
        store = self._store()
        if store is None or not hasattr(store, "put_baseline"):
            return
        store.put_baseline(
            baseline.appliance, baseline.as_dict(), at=baseline.fitted_at
        )

    def _log_event(self, kind: str, at: datetime, **fields: Any) -> None:
        store = self._store()
        if store is None or not hasattr(store, "log_event"):
            return
        store.log_event(kind, at, **fields)

    def _state(self, key: Optional[str]) -> Any:
        if not key or self.agent is None:
            return None
        return self.agent.state_of(key)

    def _store(self) -> Any:
        return getattr(self.agent, "store", None)

    def _now(self) -> datetime:
        clock = getattr(self.agent, "clock", None)
        if clock is None:
            raise RuntimeError(
                "vitals has no clock: register it on the agent before using it. "
                "Nothing here may read wall time."
            )
        return clock.now

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<VitalsModule appliances={sorted(self.appliances)} "
            f"baselines={sorted(self._baselines)}>"
        )


def _by_metric(judgement: Judgement, metric: str) -> Optional[Deviation]:
    for deviation in judgement.deviations:
        if deviation.metric == metric and deviation.judged:
            return deviation
    return None


def _temp(value: Optional[float]) -> str:
    return "unknown" if value is None else f"{value:.0f} C"
