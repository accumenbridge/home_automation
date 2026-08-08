#!/usr/bin/env python3
"""``docs/calibration.md``, made executable.

Two procedures live in that document and both of them end in numbers somebody
has to write down correctly under time pressure. This tool runs them:

* ``calibrate.py bl0940`` -- §1: the schematic constants, the P0..P4 bench
  sequence against a reference power analyser, the arithmetic of §1.4, the
  acceptance table of §1.5, and the immutable per-serial record of §1.7.
* ``calibrate.py mmwave`` -- §2: empty-room baseline, max gate, per-gate
  sensitivity, and the four acceptance runs (§2.5-§2.8) with a live readout,
  ending in the §2.11 block for the device config.

**This tool does not invent a procedure.** Every threshold, tolerance and step
below is the one in the document, cited in the code by section. Where the
document and this file disagree, the document is right and this file is a bug.
The one place the tool adds something the document does not have is where the
document assumes a number a human copies by hand and the tool can check it
instead -- the reference certificate's expiry date, for one.

THE REFUSAL THAT MATTERS
------------------------
``resistor_one`` is the **small** leg (0.51 kΩ) and ``resistor_two`` is the
series string to live (1950 kΩ). Swap them and the derived voltage reference
goes from ~17,159 to ~65,591,158 -- a factor of **3823** -- so 230 V publishes
as six hundredths of a volt. That has shipped in this tree once already
(``docs/calibration.md`` §1.0, "Closed at the Phase 2 integration pass").

So :func:`check_schematic_constants` runs **before any measurement is taken and
again before anything is written**, and it refuses values that could not be
physically right: R1 above R2, a divider ratio that puts the chip's V pin at a
voltage no ESP32 board survives, a shunt outside the range of any burden this
product fits, a derived ``Uref`` outside :data:`UREF_PLAUSIBLE`. A refused
constant writes nothing at all -- no record, no YAML block -- because a bench
pass that certifies a factor-of-3823 error is worse than no bench pass. The
same gate is why there is no ``--force``.

NO HARDWARE HERE
----------------
``--simulator`` runs both procedures against ``sim/``: a bench world with a
real :class:`~sim.devices.db_module.VirtualDBModule` and a switchable load bank
for §1, and the reference house's ``bed1`` presence node -- which sits behind a
thin partition from ``bed2``, the exact geometry §2.7 is about -- for §2. The
DUT carries a deliberate gain error so the fit has something to find, and the
reference readings come from the world's own truth, which is what a Class 0.2
analyser is standing in for.

Usage::

    tools/calibrate.py constants --shunt 5.0 --r1 0.51 --r2 1950
    tools/calibrate.py bl0940 --serial VYZ-DB-2026-000418 --meter a --simulator \\
        --reference "Yokogawa WT310E" --reference-serial 91K812345 \\
        --reference-cal-due 2026-09-30 --operator TSK
    tools/calibrate.py mmwave --node presence_bed1 --far-wall 4.2 \\
        --partition 4.2 --positions 200,300 --simulator --tuned-by RJ
    tools/calibrate.py check-records
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

__all__ = [
    "VREF_DEFAULT",
    "DATASHEET_R1_KOHM",
    "DATASHEET_R2_KOHM",
    "UREF_PLAUSIBLE",
    "GAIN_BAND",
    "CalibrationError",
    "ImplausibleConstants",
    "derive_constants",
    "check_schematic_constants",
    "Point",
    "Fit",
    "fit_constants",
    "residuals_pct",
    "Check",
    "acceptance",
    "RECORDS_DIR",
    "write_record",
    "check_record",
    "SimulatedBench",
    "run_bl0940",
    "gate_of",
    "GATE_M",
    "GATE_COUNT",
    "thresholds_for",
    "max_gate_for",
    "ZoneConfig",
    "SimulatedRadarSite",
    "run_mmwave",
    "main",
]


# =============================================================== §1  BL0940
#
# ---------------------------------------------------------- schematic constants

#: The BL0940's internal reference, volts (§1.0). Leave it alone unless a bench
#: measurement says otherwise.
VREF_DEFAULT = 1.218

#: Datasheet reference divider (§1.0). R1 is the SMALL one.
DATASHEET_R1_KOHM = 0.51
DATASHEET_R2_KOHM = 1950.0

#: Plausible band for the derived voltage reference. The datasheet divider gives
#: ~17,159 and the DB module derives the same; ESPHome's legacy constant is
#: 33,000. Swapping the legs gives ~65.6 million, which is what this band exists
#: to catch. It is deliberately wide: it is a physical-impossibility check, not
#: a tolerance.
UREF_PLAUSIBLE: Tuple[float, float] = (5_000.0, 200_000.0)

#: Divider legs this product could actually carry, kΩ. The bottom leg is a
#: single sub-kΩ resistor; the top leg is a series string to live.
R1_PLAUSIBLE_KOHM: Tuple[float, float] = (0.05, 20.0)
R2_PLAUSIBLE_KOHM: Tuple[float, float] = (100.0, 10_000.0)

#: Shunt / CT-equivalent burden this product could carry, mΩ. The package
#: default is the datasheet's 1 mΩ RL; the DB module's CT works out at 5 mΩ.
SHUNT_PLAUSIBLE_MOHM: Tuple[float, float] = (0.05, 500.0)

#: §1.5, last row. A `calibrate_linear` gain outside this band is compensating
#: for a design mismatch, not a component tolerance. ~1.92 means `legacy_mode`
#: was left at its default.
GAIN_BAND: Tuple[float, float] = (0.9, 1.1)

#: §1.4. An offset larger than this is a wiring or shielding fault and baking it
#: into a constant hides it.
OFFSET_I_LIMIT_A = 0.05

#: §1.3 sampling: the mean of 30 consecutive published samples, after the
#: reading has settled for 30 s. Single readings are not data.
SETTLE_S = 30.0
SAMPLES = 30

#: §1.2 warm-up: 10 minutes powered with the load bank at 2 kW.
WARMUP_S = 600.0
WARMUP_W = 2000.0

#: §1.5. Internal temperature rise above ambient at the end of the session.
TEMP_RISE_LIMIT_C = 15.0

#: §1.3 load-bank steps, watts.
POINT_LOADS: Dict[str, float] = {
    "P0": 0.0,
    "P0b": 5.0,
    "P1": 200.0,
    "P2": 2000.0,
    "P3": 3000.0,
}

#: §1.3 P4: 2 kW held for 30 minutes, checked against 1.000 kWh ± 0.010.
ENERGY_HOLD_S = 1800.0
ENERGY_HOLD_W = 2000.0
ENERGY_TOLERANCE_KWH = 0.010

RECORDS_DIR = REPO / "tools" / "calibration" / "records"


class CalibrationError(RuntimeError):
    """This calibration cannot be completed or cannot be trusted."""


class ImplausibleConstants(CalibrationError):
    """A constant that could not be physically right. Nothing is written."""


def derive_constants(
    shunt_mohm: float,
    r1_kohm: float,
    r2_kohm: float,
    vref: float = VREF_DEFAULT,
) -> Dict[str, float]:
    """The four constants ESPHome derives with ``legacy_mode: false`` (§1.0).

    Reproduced from the BL0940 application note exactly as the component does
    it, so ``esphome config <device>.yaml | grep voltage_reference`` and this
    function are checkable against each other -- which is the whole point of
    §1.0's "anything in the millions means the legs are swapped again".
    """
    if vref <= 0 or r1_kohm <= 0 or r2_kohm <= 0 or shunt_mohm <= 0:
        raise ImplausibleConstants(
            f"every constant must be positive: shunt={shunt_mohm}, r1={r1_kohm}, "
            f"r2={r2_kohm}, vref={vref}"
        )
    uref = 79931.0 / vref * (r1_kohm * 1000.0) / (r1_kohm + r2_kohm)
    iref = 324004.0 * shunt_mohm / vref
    pref = uref * iref * 4046.0 / 324004.0 / 79931.0
    eref = pref * 3600000.0 / (1638.4 * 256.0)
    return {"uref": uref, "iref": iref, "pref": pref, "eref": eref}


def check_schematic_constants(
    *,
    shunt_mohm: float,
    r1_kohm: float,
    r2_kohm: float,
    vref: float = VREF_DEFAULT,
    legacy_mode: bool = False,
) -> List[str]:
    """Every reason these constants could not describe a real board (§1.5).

    Returns a list of problems; empty means "physically possible". This is not a
    tolerance check -- the bench fit does that later. It is the gate that stops
    a board being certified against somebody else's shunt or against a divider
    the wrong way round.
    """
    problems: List[str] = []

    if legacy_mode:
        problems.append(
            "legacy_mode is true, which is ESPHome's DEFAULT and means the "
            "component ignores this board entirely and applies the reference "
            "design's constants (UREF=33000, IREF=275000). On this product that "
            "is a factor of ~1.92 on voltage and power, straight onto a rupee "
            "figure. Set legacy_mode: false (docs/calibration.md §1.0)."
        )

    if r1_kohm >= r2_kohm:
        swap = (r1_kohm / r2_kohm) if r2_kohm > 0 else float("inf")
        problems.append(
            f"resistor_one ({r1_kohm} kΩ) is not smaller than resistor_two "
            f"({r2_kohm} kΩ). R1 is the SMALL leg, the one the chip's V pin sits "
            f"across. As given, the derived Uref is {swap:.1f}x too large and voltage "
            f"publishes {swap:.1f}x low -- the datasheet pair 0.51/1950 swapped is "
            "the 3823x case in docs/calibration.md §1.0, a fraction of a volt where "
            "230 V should be."
        )

    if not R1_PLAUSIBLE_KOHM[0] <= r1_kohm <= R1_PLAUSIBLE_KOHM[1]:
        problems.append(
            f"resistor_one ({r1_kohm} kΩ) is outside {R1_PLAUSIBLE_KOHM} kΩ; the "
            f"bottom leg of this divider is a sub-kΩ part ({DATASHEET_R1_KOHM} kΩ "
            "on the reference schematic)"
        )
    if not R2_PLAUSIBLE_KOHM[0] <= r2_kohm <= R2_PLAUSIBLE_KOHM[1]:
        problems.append(
            f"resistor_two ({r2_kohm} kΩ) is outside {R2_PLAUSIBLE_KOHM} kΩ; the "
            f"top leg is a series string to live ({DATASHEET_R2_KOHM} kΩ, 5 x 390 kΩ, "
            "on the reference schematic)"
        )
    if not SHUNT_PLAUSIBLE_MOHM[0] <= shunt_mohm <= SHUNT_PLAUSIBLE_MOHM[1]:
        problems.append(
            f"resistor_shunt ({shunt_mohm} mΩ) is outside {SHUNT_PLAUSIBLE_MOHM} mΩ. "
            "On a CT board this is the CT's equivalent shunt (5 mΩ for a "
            "100 A : 50 mA clamp into a 10 Ω burden), not the burden resistor."
        )
    if not 0.5 <= vref <= 3.0:
        problems.append(
            f"reference_voltage ({vref} V) is not near the chip's internal 1.218 V; "
            "leave it alone unless a bench measurement says otherwise (§1.0)"
        )

    if not problems or all("resistor_" not in p for p in problems):
        derived = derive_constants(shunt_mohm, r1_kohm, r2_kohm, vref)
        low, high = UREF_PLAUSIBLE
        if not low <= derived["uref"] <= high:
            problems.append(
                f"derived Uref is {derived['uref']:.0f}, outside the plausible band "
                f"{low:.0f}..{high:.0f}. The datasheet divider derives ~17159; "
                "anything in the millions means the two legs are swapped "
                "(docs/calibration.md §1.0)."
            )
    return problems


# ------------------------------------------------------------- the measurement


@dataclass
class Point:
    """One §1.3 measurement point: the reference and the DUT, side by side."""

    id: str
    ref_v: Optional[float] = None
    ref_a: Optional[float] = None
    ref_w: Optional[float] = None
    raw_v: Optional[float] = None
    raw_a: Optional[float] = None
    raw_w: Optional[float] = None

    def as_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"id": self.id}
        for key in ("ref_v", "ref_a", "ref_w", "raw_v", "raw_a", "raw_w"):
            value = getattr(self, key)
            if value is not None:
                out[key] = round(float(value), 4)
        return out


@dataclass(frozen=True)
class Fit:
    """The four constants of §1.4, expressed as ``raw -> actual``."""

    gain_v: float
    gain_i: float
    offset_i: float
    gain_p: float

    def as_dict(self) -> Dict[str, float]:
        return {
            "gain_v": round(self.gain_v, 5),
            "gain_i": round(self.gain_i, 5),
            "offset_i": round(self.offset_i, 5),
            "gain_p": round(self.gain_p, 5),
        }


def _point(points: Sequence[Point], point_id: str) -> Point:
    for point in points:
        if point.id == point_id:
            return point
    raise CalibrationError(f"the sequence is missing {point_id}; §1.3 needs it")


def fit_constants(points: Sequence[Point]) -> Fit:
    """§1.4, verbatim.

    Voltage: single-point ratiometric gain at P2, no offset -- the divider is a
    ratio and forcing a fit through the origin avoids inventing an offset out of
    measurement noise. Current: two-point fit across P1 and P2, because burden
    tolerance and CT low-end non-linearity are different error sources and one
    constant cannot absorb both. Power: single gain at P2.
    """
    p1, p2 = _point(points, "P1"), _point(points, "P2")
    for point in (p1, p2):
        if None in (point.ref_v, point.ref_a, point.ref_w, point.raw_v, point.raw_a, point.raw_w):
            raise CalibrationError(f"{point.id} is incomplete; the fit needs all six numbers")

    if p2.raw_v == 0 or p2.raw_w == 0:
        raise CalibrationError(
            "P2 published zero volts or zero watts. That is not a calibration "
            "candidate -- check the 4.7 kΩ pull-up on the BL0940 TX line (§1.2.3) "
            "and the resistor ordering (§1.0)."
        )
    gain_v = float(p2.ref_v) / float(p2.raw_v)
    denominator = float(p2.raw_a) - float(p1.raw_a)
    if abs(denominator) < 1e-9:
        raise CalibrationError(
            "P1 and P2 published the same current, so the two-point current fit "
            "has no slope. The load bank did not change, or the CT is not on it."
        )
    gain_i = (float(p2.ref_a) - float(p1.ref_a)) / denominator
    offset_i = float(p1.ref_a) - gain_i * float(p1.raw_a)
    gain_p = float(p2.ref_w) / float(p2.raw_w)
    return Fit(gain_v=gain_v, gain_i=gain_i, offset_i=offset_i, gain_p=gain_p)


def _pct(corrected: float, reference: float) -> float:
    if reference == 0:
        return 0.0
    return (corrected - reference) / reference * 100.0


def residuals_pct(points: Sequence[Point], fit: Fit) -> Dict[str, float]:
    """What is left after the fit, at P1 and P3, as a percentage of reading."""
    out: Dict[str, float] = {}
    for label, point_id in (("p1", "P1"), ("p3", "P3")):
        try:
            point = _point(points, point_id)
        except CalibrationError:
            continue
        if point.raw_v is not None and point.ref_v:
            out[f"v_{label}"] = round(_pct(point.raw_v * fit.gain_v, point.ref_v), 3)
        if point.raw_a is not None and point.ref_a:
            corrected = point.raw_a * fit.gain_i + fit.offset_i
            out[f"i_{label}"] = round(_pct(corrected, point.ref_a), 3)
        if point.raw_w is not None and point.ref_w:
            out[f"p_{label}"] = round(_pct(point.raw_w * fit.gain_p, point.ref_w), 3)
    return out


@dataclass
class Check:
    """One line of the §1.5 acceptance table, evaluated."""

    name: str
    ok: bool
    detail: str

    def render(self) -> str:
        return f"  {'PASS' if self.ok else 'FAIL'}  {self.name:<28} {self.detail}"


def _within(value: float, limit: float) -> bool:
    return abs(value) <= limit + 1e-9


def acceptance(
    points: Sequence[Point],
    fit: Fit,
    *,
    energy_ref_kwh: Optional[float] = None,
    energy_dut_kwh: Optional[float] = None,
    temp_rise_c: Optional[float] = None,
    drift_pct: Optional[float] = None,
    schematic_problems: Sequence[str] = (),
    waveform: str = "sine",
) -> List[Check]:
    """The whole of §1.5. A unit passes only if every line passes."""
    checks: List[Check] = []

    checks.append(
        Check(
            "supply waveform",
            waveform == "sine",
            f"{waveform} -- §1 rule 1: never calibrate on an inverter supply",
        )
    )
    checks.append(
        Check(
            "config sanity",
            not schematic_problems,
            "legacy_mode false, resistor_one < resistor_two, shunt plausible"
            if not schematic_problems
            else f"{len(schematic_problems)} problem(s): {schematic_problems[0]}",
        )
    )

    # Voltage: ±0.5 % of reading or ±1.0 V, whichever is larger.
    for point_id in ("P1", "P2", "P3"):
        point = _point(points, point_id)
        corrected = float(point.raw_v) * fit.gain_v
        error = corrected - float(point.ref_v)
        limit = max(0.005 * float(point.ref_v), 1.0)
        checks.append(
            Check(
                f"voltage {point_id}",
                _within(error, limit),
                f"{corrected:.2f} V vs {point.ref_v:.2f} V ref "
                f"({error:+.3f} V, limit ±{limit:.3f} V)",
            )
        )

    # Current: ±1.5 % at P1, ±1.0 % at P2 and P3.
    for point_id, limit_pct in (("P1", 1.5), ("P2", 1.0), ("P3", 1.0)):
        point = _point(points, point_id)
        corrected = float(point.raw_a) * fit.gain_i + fit.offset_i
        error = _pct(corrected, float(point.ref_a))
        checks.append(
            Check(
                f"current {point_id}",
                _within(error, limit_pct),
                f"{corrected:.4f} A vs {point.ref_a:.4f} A ref "
                f"({error:+.2f} %, limit ±{limit_pct} %)",
            )
        )

    # Active power: ±2.0 % at P1, ±1.0 % at P2 and P3.
    for point_id, limit_pct in (("P1", 2.0), ("P2", 1.0), ("P3", 1.0)):
        point = _point(points, point_id)
        corrected = float(point.raw_w) * fit.gain_p
        error = _pct(corrected, float(point.ref_w))
        checks.append(
            Check(
                f"power {point_id}",
                _within(error, limit_pct),
                f"{corrected:.1f} W vs {point.ref_w:.1f} W ref "
                f"({error:+.2f} %, limit ±{limit_pct} %)",
            )
        )

    # Power gain should be within 0.5 % of gain_v * gain_i, or the chip is
    # seeing a phase error between its channels.
    product = fit.gain_v * fit.gain_i
    phase_error = _pct(fit.gain_p, product) if product else 0.0
    checks.append(
        Check(
            "gain_p vs gain_v*gain_i",
            _within(phase_error, 0.5),
            f"{fit.gain_p:.5f} vs {product:.5f} ({phase_error:+.2f} %, limit ±0.5 %) "
            "-- a miss here is a phase error, check the CT is on the voltage tap's phase",
        )
    )

    # Anti-creep, both directions (§1.5).
    p0 = _point(points, "P0")
    checks.append(
        Check(
            "anti-creep P0",
            p0.raw_a == 0.0 and p0.raw_w == 0.0,
            f"{p0.raw_a} A / {p0.raw_w} W with the bank off (must be exactly 0.0)",
        )
    )
    p0b = _point(points, "P0b")
    checks.append(
        Check(
            "anti-creep P0b",
            bool(p0b.raw_w),
            f"{p0b.raw_w} W on a ~5 W lamp (must be non-zero, or the threshold is "
            "swallowing real loads)",
        )
    )

    # Sign: power positive at every point (§1.5).
    negatives = [p.id for p in points if p.raw_w is not None and p.raw_w < 0]
    checks.append(
        Check(
            "sign",
            not negatives,
            "power positive at every point"
            if not negatives
            else f"negative at {negatives} -- turn the CT around, do not negate in software",
        )
    )

    # Gains within 0.9..1.1 (§1.5, last row).
    for name, value in (("gain_v", fit.gain_v), ("gain_i", fit.gain_i), ("gain_p", fit.gain_p)):
        ok = GAIN_BAND[0] <= value <= GAIN_BAND[1]
        hint = ""
        if not ok and 1.8 <= value <= 2.05:
            hint = " -- near 1.92: legacy_mode was left at its default"
        if not ok and value <= 0.6:
            hint = " -- a gain this small means the raw reading is far too big; check §1.0"
        checks.append(
            Check(f"{name} in band", ok, f"{value:.5f} (band {GAIN_BAND}){hint}")
        )
    checks.append(
        Check(
            "offset_i",
            _within(fit.offset_i, OFFSET_I_LIMIT_A),
            f"{fit.offset_i:+.4f} A (limit ±{OFFSET_I_LIMIT_A} A) -- more than this "
            "is a wiring or shielding problem, not a constant",
        )
    )

    if energy_ref_kwh is not None and energy_dut_kwh is not None:
        error = energy_dut_kwh - energy_ref_kwh
        checks.append(
            Check(
                "energy P4",
                _within(error, ENERGY_TOLERANCE_KWH),
                f"{energy_dut_kwh:.4f} kWh vs {energy_ref_kwh:.4f} kWh "
                f"({error:+.4f} kWh, limit ±{ENERGY_TOLERANCE_KWH}) -- a miss with a "
                "passing power figure is a firmware integration bug, not a constant",
            )
        )
    if drift_pct is not None:
        checks.append(
            Check(
                "warm-up drift",
                _within(drift_pct, 0.5),
                f"{drift_pct:+.2f} % on the repeated P2 (limit ±0.5 %)",
            )
        )
    if temp_rise_c is not None:
        checks.append(
            Check(
                "internal temp rise",
                temp_rise_c <= TEMP_RISE_LIMIT_C,
                f"{temp_rise_c:.1f} °C above ambient (limit {TEMP_RISE_LIMIT_C} °C)",
            )
        )
    else:
        checks.append(
            Check(
                "internal temp rise",
                False,
                "not measured. §1.5 has an acceptance line for it, so a record "
                "without it certifies less than it claims to.",
            )
        )
    return checks


def calibrate_linear_yaml(points: Sequence[Point], fit: Fit) -> str:
    """The §1.4 filter block, as ``raw -> actual`` datapoints.

    Emitted only on a PASS. These sit **on top of** the ``legacy_mode: false``
    resistor block, never instead of it.
    """
    p1, p2 = _point(points, "P1"), _point(points, "P2")
    return "\n".join(
        [
            "    voltage:",
            "      filters:",
            "        - calibrate_linear:",
            "            - 0.0 -> 0.0",
            f"            - {p2.raw_v:.3f} -> {p2.ref_v:.3f}        # V_raw(P2) -> V_ref(P2)",
            "    current:",
            "      filters:",
            "        - calibrate_linear:",
            f"            - {p1.raw_a:.4f} -> {p1.ref_a:.4f}      # P1",
            f"            - {p2.raw_a:.4f} -> {p2.ref_a:.4f}      # P2",
            "    power:",
            "      filters:",
            "        - calibrate_linear:",
            "            - 0.0 -> 0.0",
            f"            - {p2.raw_w:.2f} -> {p2.ref_w:.2f}      # P2",
        ]
    )


# ------------------------------------------------------------------- the record


def write_record(record: Dict[str, Any], *, directory: Path = RECORDS_DIR) -> Path:
    """Write one §1.7 record. Refuses to overwrite: a record is immutable."""
    serial = record["serial"]
    directory = Path(directory)
    path = directory / f"{serial}.json"
    if path.exists():
        raise CalibrationError(
            f"{path} already exists. A calibration record is immutable (§1.7). "
            "Move the old one aside deliberately if this unit was genuinely "
            "re-calibrated -- do not let a tool overwrite the history of a board."
        )
    directory.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2, sort_keys=False) + "\n")
    return path


def check_record(record: Dict[str, Any]) -> List[str]:
    """Re-derive a record from its own points and report every inconsistency.

    §1.7: *"A record with ``result: PASS`` and any residual outside §1.5 is a
    process failure and must be caught by the checker that runs over these
    files, not by a human reading them."* This is that checker.
    """
    problems: List[str] = []
    serial = record.get("serial", "<no serial>")

    block = record.get("bl0940") or {}
    try:
        problems.extend(
            f"{serial}: {problem}"
            for problem in check_schematic_constants(
                shunt_mohm=float(block["resistor_shunt_mohm"]),
                r1_kohm=float(block["resistor_one_kohm"]),
                r2_kohm=float(block["resistor_two_kohm"]),
                vref=float(block.get("reference_voltage", VREF_DEFAULT)),
                legacy_mode=bool(block.get("legacy_mode", True)),
            )
        )
        derived = derive_constants(
            float(block["resistor_shunt_mohm"]),
            float(block["resistor_one_kohm"]),
            float(block["resistor_two_kohm"]),
            float(block.get("reference_voltage", VREF_DEFAULT)),
        )
        for key, value in (block.get("derived") or {}).items():
            if abs(derived[key] - float(value)) > max(1.0, abs(derived[key]) * 1e-4):
                problems.append(
                    f"{serial}: recorded {key}={value} but the recorded resistors "
                    f"derive {derived[key]:.3f}"
                )
    except (KeyError, TypeError, ValueError) as exc:
        problems.append(f"{serial}: bl0940 block is unusable ({exc})")

    points = [
        Point(
            id=p["id"],
            ref_v=p.get("ref_v"),
            ref_a=p.get("ref_a"),
            ref_w=p.get("ref_w"),
            raw_v=p.get("raw_v"),
            raw_a=p.get("raw_a"),
            raw_w=p.get("raw_w"),
        )
        for p in record.get("points") or []
    ]
    try:
        fit = fit_constants(points)
    except CalibrationError as exc:
        problems.append(f"{serial}: cannot re-fit the recorded points ({exc})")
        return problems

    for key, value in (record.get("constants") or {}).items():
        recomputed = getattr(fit, key, None)
        if recomputed is None:
            problems.append(f"{serial}: unknown constant {key!r} in the record")
        elif abs(recomputed - float(value)) > 5e-4:
            problems.append(
                f"{serial}: recorded {key}={value} but the recorded points fit "
                f"{recomputed:.5f}"
            )

    energy = record.get("energy_check") or {}
    checks = acceptance(
        points,
        fit,
        energy_ref_kwh=energy.get("ref_kwh"),
        energy_dut_kwh=energy.get("dut_kwh"),
        temp_rise_c=record.get("internal_temp_rise_c"),
        schematic_problems=(),
        waveform=str(record.get("supply_waveform", "sine")),
    )
    failed = [check for check in checks if not check.ok]
    if failed and str(record.get("result")) == "PASS":
        problems.append(
            f"{serial}: result is PASS but {len(failed)} acceptance line(s) fail: "
            + "; ".join(f"{c.name} ({c.detail})" for c in failed[:3])
        )
    if not failed and str(record.get("result")) not in ("PASS", "FAIL"):
        problems.append(f"{serial}: result is {record.get('result')!r}, not PASS or FAIL")

    due = str((record.get("reference") or {}).get("cal_due", ""))
    date = str(record.get("date", ""))
    if due and date and due < date[: len(due)]:
        problems.append(
            f"{serial}: the reference instrument's certificate expired {due}, before "
            f"this calibration on {date[:10]}. A reference out of date measures nothing."
        )

    # §1.7 records are committed and the enclosure's QR code points at them, so
    # the records directory is a claim about boards that exist. A --simulator run
    # is a rehearsal of the procedure, not a measurement of a board: it belongs
    # in a scratch directory (`--records /tmp/...`), and finding one here means
    # somebody is about to ship a certificate for a serial nobody metered.
    # Provenance is deliberately *not* checked here: this function answers "is
    # this record consistent with its own points", and a simulator record can be
    # perfectly consistent and still not be a calibration. Where that matters is
    # the committed records directory, so `check-records` makes that call.
    return problems


# --------------------------------------------------------------- bench backend


class Bench:
    """What §1 needs from the world: a load bank, a DUT and a reference.

    A live bench drives a switchable resistive bank and reads a Yokogawa over
    USB; :class:`SimulatedBench` models both. Everything above this class -- the
    sequence, the arithmetic, the acceptance table, the refusals -- is identical
    either way.

    ``simulated`` is the one thing that must not be identical, and it goes into
    the §1.7 record. A record is a signature: it says these constants came off
    this serial against a certificated reference, and the enclosure carries a QR
    code pointing at it. A file produced by ``--simulator`` that is
    indistinguishable from a bench file is a certificate for a board nobody
    measured -- and since the records are committed, it is one that outlives
    everybody who knew how it was made.
    """

    label = "abstract"
    #: Whether the numbers below came from a model rather than from a board.
    simulated = True

    def set_load(self, watts: float) -> None:
        raise NotImplementedError

    def advance(self, seconds: float) -> None:
        raise NotImplementedError

    def sample(self, count: int) -> Tuple[Point, str]:
        """Mean of ``count`` consecutive published samples, plus a note."""
        raise NotImplementedError

    def energy_kwh(self) -> float:
        raise NotImplementedError

    def waveform(self) -> str:
        raise NotImplementedError

    def ambient_c(self) -> float:
        raise NotImplementedError

    def internal_temp_rise_c(self) -> Optional[float]:
        raise NotImplementedError

    def session_time(self) -> str:
        raise NotImplementedError

    def device_facts(self) -> Dict[str, Any]:
        return {}

    def close(self) -> None:
        pass


class SimulatedBench(Bench):
    """A real ``VirtualDBModule`` on a bench world, with a switchable bank.

    The DUT's meter carries ``error`` -- the gain the board actually has before
    calibration -- so the fit has something real to find. Reference readings are
    the world's own truth, which is what a Class 0.2 analyser stands in for; the
    DUT sees them through its error and its ADC noise.
    """

    label = "simulator (a virtual BL0940 with a deliberate gain error)"

    #: What an uncalibrated board off this BOM looks like: a couple of percent
    #: of divider and burden tolerance, and a small CT offset. ``gain_p`` is the
    #: **product** of the two channel errors and not a free parameter: the chip
    #: computes power from the same V and I samples, so the only way power can
    #: err by more than that product is a phase error between the channels --
    #: which is precisely what §1.4's `gain_p vs gain_v*gain_i` cross-check
    #: exists to detect. A model that got this wrong would make that check fire
    #: on every board and teach the bench to ignore it.
    DEFAULT_ERROR = {
        "gain_v": 1.011,
        "gain_i": 0.992,
        "offset_i": 0.0021,
        "gain_p": 1.011 * 0.992,
    }
    DEFAULT_NOISE = {"voltage": 0.05, "current": 0.001, "power": 0.4}

    def __init__(
        self,
        *,
        meter: str = "a",
        error: Optional[Dict[str, float]] = None,
        noise: Optional[Dict[str, float]] = None,
        internal_temp_rise_c: float = 11.2,
        waveform: str = "sine",
        seed: int = 7,
    ) -> None:
        from sim.clock import VirtualClock
        from sim.devices.db_module import VirtualDBModule
        from sim.world import World

        self.meter = meter
        self.prefix = f"meter_{meter}_"
        self._temp_rise = internal_temp_rise_c
        self._waveform = waveform
        self.clock = VirtualClock()
        config = {
            "tick": 1.0,
            # A stable feed, sagging a little with load -- §1.1 wants mains
            # within ±3 % over the session, not a mathematically perfect rail.
            "grid": {
                "mains_present": True,
                "nominal_voltage": 231.5,
                "frequency": 50.0,
                "sag_v_per_w": 0.0009,
            },
            "rooms": {"bench": {"temperature": 29.4, "humidity": 55.0, "depth_cm": 300.0}},
            "loads": {
                "load_bank": {
                    "room": "bench",
                    "kind": "socket",
                    "rated_w": 0.0,
                    "power_factor": 0.999,
                    "heat_fraction": 0.0,
                }
            },
        }
        if waveform != "sine":
            # §1 rule 1 exists because this bench is possible to set up by
            # accident: a socket on the inverter-backed rail during an outage.
            config["grid"]["inverter"] = {
                "battery_wh": 100000.0,
                "soc": 1.0,
                "max_output_w": 5000.0,
                "waveform": waveform,
                "online": False,
                "efficiency": 0.85,
            }
        self.world = World.from_config(config, self.clock, seed=seed)
        self.world.start()
        self.device = VirtualDBModule(
            "dut",
            self.world,
            config={
                "type": "db_module",
                "channels": [],
                f"meter_{meter}": ["load_bank"],
                f"meter_{'b' if meter == 'a' else 'a'}": "none",
                f"meter_{meter}_calibration": dict(error or self.DEFAULT_ERROR),
                f"meter_{meter}_noise": dict(noise if noise is not None else self.DEFAULT_NOISE),
            },
        )
        self.world.register_device(self.device)
        self.load = self.world.load("load_bank")
        if waveform != "sine":
            # §1 rule 1. Modelled so the refusal can be exercised: a modified
            # sine bench is not a bench.
            self.world.grid.mains_present = False
            self.world.inverter_on()

    # ----------------------------------------------------------------- bench

    def set_load(self, watts: float) -> None:
        self.load.rated_w = float(watts)
        self.world.set_load("load_bank", watts > 0.0)

    def advance(self, seconds: float) -> None:
        self.clock.advance(seconds)

    def sample(self, count: int) -> Tuple[Point, str]:
        from sim.esphome_api import UNAVAILABLE

        readings: Dict[str, List[float]] = {"raw_v": [], "raw_a": [], "raw_w": []}
        reference: Dict[str, List[float]] = {"ref_v": [], "ref_a": [], "ref_w": []}
        unavailable = 0
        for _ in range(count):
            self.clock.advance(1.0)
            self.world.integrate_now()
            states = {
                "raw_v": self.device.api.entity(f"{self.prefix}voltage").state,
                "raw_a": self.device.api.entity(f"{self.prefix}current").state,
                "raw_w": self.device.api.entity(f"{self.prefix}power").state,
            }
            if any(value is UNAVAILABLE for value in states.values()):
                unavailable += 1
                continue
            for key, value in states.items():
                readings[key].append(float(value))
            reference["ref_v"].append(float(self.world.grid.voltage))
            reference["ref_a"].append(float(self.load.current_a))
            reference["ref_w"].append(float(self.load.power_w))

        if unavailable == count:
            return (
                Point(id="?"),
                f"every one of {count} samples was unavailable -- "
                "the DUT is publishing nothing measurable",
            )

        def mean(values: List[float]) -> float:
            return sum(values) / len(values) if values else 0.0

        point = Point(
            id="?",
            raw_v=mean(readings["raw_v"]),
            raw_a=mean(readings["raw_a"]),
            raw_w=mean(readings["raw_w"]),
            ref_v=mean(reference["ref_v"]),
            ref_a=mean(reference["ref_a"]),
            ref_w=mean(reference["ref_w"]),
        )
        note = f"mean of {len(readings['raw_v'])} samples"
        if unavailable:
            note += f" ({unavailable} unavailable and excluded)"
        return point, note

    def energy_kwh(self) -> float:
        from sim.esphome_api import UNAVAILABLE

        state = self.device.api.entity(f"{self.prefix}energy").state
        return 0.0 if state is UNAVAILABLE else float(state)

    def waveform(self) -> str:
        return str(self.world.grid.waveform.value)

    def ambient_c(self) -> float:
        return float(self.world.room("bench").temperature)

    def internal_temp_rise_c(self) -> Optional[float]:
        return self._temp_rise

    def session_time(self) -> str:
        return self.clock.now.isoformat()

    def device_facts(self) -> Dict[str, Any]:
        return {
            "mac": self.device.api.device_info.mac_address,
            "firmware": self.device.api.entity("veyviz_version").state,
            "device_type": self.device.device_type,
        }

    def close(self) -> None:
        self.world.stop()


# ------------------------------------------------------------ the §1 procedure


def run_bl0940(
    bench: Bench,
    *,
    serial: str,
    meter: str,
    shunt_mohm: float,
    r1_kohm: float,
    r2_kohm: float,
    vref: float = VREF_DEFAULT,
    legacy_mode: bool = False,
    operator: str = "",
    reference: Optional[Dict[str, str]] = None,
    board_lot: str = "",
    ct_lot: str = "",
    method: str = "individual",
    batch_id: str = "",
    log: Callable[[str], None] = print,
) -> Dict[str, Any]:
    """§1.0 -> §1.7 in order, and the order is the point.

    The schematic constants come **first**: they get the reading to within a few
    percent of correct. The bench fit comes second and trims what is left. Doing
    it the other way round produces a gain that passes §1.5 today and moves the
    moment anything about the board changes.

    Returns the §1.7 record. Writing it is the caller's decision, because a FAIL
    is still a record and a refusal is not a record at all.
    """
    # §1.0. Before any measurement. A refusal here writes nothing and measures
    # nothing: there is no point calibrating a board whose constants could not
    # describe a real divider.
    problems = check_schematic_constants(
        shunt_mohm=shunt_mohm,
        r1_kohm=r1_kohm,
        r2_kohm=r2_kohm,
        vref=vref,
        legacy_mode=legacy_mode,
    )
    if problems:
        raise ImplausibleConstants(
            "refusing to calibrate against constants that could not be physically "
            "right:\n" + "\n".join(f"  - {problem}" for problem in problems)
        )
    derived = derive_constants(shunt_mohm, r1_kohm, r2_kohm, vref)
    log(
        f"  constants  shunt={shunt_mohm} mΩ  R1={r1_kohm} kΩ  R2={r2_kohm} kΩ  "
        f"-> Uref={derived['uref']:.1f}  Iref={derived['iref']:.1f}  "
        f"Pref={derived['pref']:.3f}  Eref={derived['eref']:.3f}"
    )

    # §1 rule 1: never calibrate on an inverter supply.
    waveform = bench.waveform()
    if waveform != "sine":
        raise CalibrationError(
            f"the bench supply is {waveform}. A modified-sine waveform makes the "
            "BL0940's RMS voltage and active power untrustworthy by construction, "
            "so a calibration done on one is a fiction (docs/calibration.md §1, "
            "rule 1). Move to grid mains or a pure-sine source."
        )

    # §1.1: a reference must be at least 4x better than the acceptance limit,
    # and its certificate must be in date. The second half is checkable here.
    reference = dict(reference or {})
    session = bench.session_time()
    cal_due = reference.get("cal_due", "")
    if not reference.get("instrument"):
        raise CalibrationError(
            "no reference instrument recorded. §1.7 keeps it because a record "
            "whose reference is unknown cannot be defended later."
        )
    if not cal_due:
        raise CalibrationError(
            "no calibration-due date for the reference instrument. §1.1 requires "
            "a certificate in date; an undated one is not a reference."
        )
    if cal_due < session[:10]:
        raise CalibrationError(
            f"the reference instrument's certificate expired on {cal_due} and this "
            f"session is {session[:10]}. Everything measured against it would be "
            "uncertified. Get the analyser recalibrated."
        )

    # §1.2.3: confirm the DUT is publishing a number before anything else.
    # Intermittent `unavailable` at this stage is almost always the missing or
    # badly placed 4.7 kΩ pull-up on the BL0940 TX / MCU RX line. Fix the board;
    # do not proceed.
    bench.set_load(WARMUP_W)
    bench.advance(5.0)
    probe, note = bench.sample(3)
    if probe.raw_v is None:
        raise CalibrationError(
            f"the DUT is not publishing a voltage ({note}). Check the 4.7 kΩ "
            "pull-up on the BL0940 TX / MCU RX line (wiring-and-pinmap.md §1.3, "
            "docs/calibration.md §1.2.3). Fix the board; do not calibrate around it."
        )

    # §1.2: warm-up, ten minutes at 2 kW.
    log(f"  warm-up    {WARMUP_S / 60:.0f} min at {WARMUP_W:.0f} W")
    bench.advance(WARMUP_S)

    points: List[Point] = []
    for point_id, watts in POINT_LOADS.items():
        bench.set_load(watts)
        bench.advance(SETTLE_S)
        point, note = bench.sample(SAMPLES)
        point.id = point_id
        points.append(point)
        log(
            f"  {point_id:<4}       bank {watts:6.0f} W   "
            f"DUT {point.raw_v:7.2f} V {point.raw_a:7.4f} A {point.raw_w:8.2f} W   "
            f"ref {point.ref_v:7.2f} V {point.ref_a:7.4f} A {point.ref_w:8.2f} W   "
            f"({note})"
        )

    fit = fit_constants(points)

    # §1.3 P4: 2 kW for thirty minutes. Energy is not a separate constant -- the
    # DUT's raw accumulation is corrected by gain_P, which is arithmetically
    # what the calibrate_linear filter will do once it is flashed, so this
    # checks the integration rather than re-checking the power gain.
    bench.set_load(ENERGY_HOLD_W)
    bench.advance(SETTLE_S)
    energy_start = bench.energy_kwh()
    bench.advance(ENERGY_HOLD_S)
    energy_raw = bench.energy_kwh() - energy_start
    energy_dut = energy_raw * fit.gain_p
    energy_ref = ENERGY_HOLD_W * ENERGY_HOLD_S / 3600.0 / 1000.0
    log(
        f"  P4         {ENERGY_HOLD_S / 60:.0f} min at {ENERGY_HOLD_W:.0f} W   "
        f"DUT {energy_dut:.4f} kWh (raw {energy_raw:.4f} x gain_P) vs "
        f"{energy_ref:.4f} kWh ref"
    )

    # §1.5, warm-up drift: repeat P2 at the end of the session.
    bench.set_load(POINT_LOADS["P2"])
    bench.advance(SETTLE_S)
    repeat, _note = bench.sample(SAMPLES)
    p2 = _point(points, "P2")
    drift_pct = _pct(float(repeat.raw_w), float(p2.raw_w))
    log(f"  P2 repeat  {repeat.raw_w:.2f} W vs {p2.raw_w:.2f} W ({drift_pct:+.2f} %)")

    checks = acceptance(
        points,
        fit,
        energy_ref_kwh=energy_ref,
        energy_dut_kwh=energy_dut,
        temp_rise_c=bench.internal_temp_rise_c(),
        drift_pct=drift_pct,
        schematic_problems=problems,
        waveform=waveform,
    )
    passed = all(check.ok for check in checks)

    facts = bench.device_facts()
    record = {
        "serial": serial,
        "device_type": facts.get("device_type", "db_module"),
        "mac": facts.get("mac", ""),
        "firmware": facts.get("firmware", ""),
        "board_lot": board_lot,
        "ct_lot": ct_lot,
        "meter": meter,
        "method": method,
        "batch_id": batch_id,
        "operator": operator,
        "date": session,
        "reference": reference,
        "ambient_c": round(bench.ambient_c(), 1),
        "supply_waveform": waveform,
        # Not in §1.7's example, because §1.7 describes a bench and assumes one.
        # The tool can produce a record without a board in the room, so the
        # record has to say which it was: a QR code on an enclosure that resolves
        # to a simulated calibration is worse than no QR code at all.
        "bench": {"source": bench.label, "simulated": bool(bench.simulated)},
        "bl0940": {
            "legacy_mode": legacy_mode,
            "reference_voltage": vref,
            "resistor_shunt_mohm": shunt_mohm,
            "resistor_one_kohm": r1_kohm,
            "resistor_two_kohm": r2_kohm,
            "derived": {key: round(value, 3) for key, value in derived.items()},
        },
        "points": [point.as_dict() for point in points],
        "constants": fit.as_dict(),
        "residuals_pct": residuals_pct(points, fit),
        "energy_check": {
            "minutes": ENERGY_HOLD_S / 60.0,
            "ref_kwh": round(energy_ref, 4),
            "dut_kwh": round(energy_dut, 4),
            "method": "raw accumulation corrected by gain_p (filters not yet flashed)",
        },
        "internal_temp_rise_c": bench.internal_temp_rise_c(),
        "warmup_drift_pct": round(drift_pct, 3),
        "result": "PASS" if passed else "FAIL",
        "checks": [
            {"name": check.name, "ok": check.ok, "detail": check.detail}
            for check in checks
        ],
    }
    return record


# ================================================================ §2  mmWave
#
# LD2410: 9 range gates, 0.75 m each, 0..6.0 m.

GATE_M = 0.75
GATE_COUNT = 9

#: §2.4 headroom over the observed noise, and the floors that stop a threshold
#: being set below the sensor's own noise. (TCB against the first ten rooms.)
THRESHOLD_MARGIN = 15.0
MOVING_FLOOR = 20.0
STILL_FLOOR = 25.0
#: §2.4: gates above the max gate get maximum insensitivity.
GATE_CLOSED = 100.0

BASELINE_S = 60.0
HOLD_TEST_S = 120.0
HOLD_TRIALS = 3
AIR_TEST_S = 300.0
BLEED_WALK_S = 60.0
BLEED_STILL_S = 60.0
BLEED_TRIALS = 3
STILL_HOLD_S = 600.0
#: §2.8: still energy must clear the gate threshold by this margin, 95 % of the
#: time, with zero presence dropouts.
STILL_HOLD_MARGIN = 10.0
STILL_HOLD_FRACTION = 0.95
#: §2.9 defaults. Longer in a bedroom because a false clear costs more there.
ABSENCE_DELAY_S = {"lighting": 30.0, "bedroom": 120.0}
ENTRY_LATENCY_S = 2.0
PIR_LATENCY_S = 3.0


def gate_of(distance_m: float) -> int:
    """``gate(d) = floor(d / 0.75)``, clamped to the module's last gate (§2)."""
    if distance_m < 0:
        raise CalibrationError(f"negative distance {distance_m}")
    return min(GATE_COUNT - 1, int(math.floor(distance_m / GATE_M)))


def max_gate_for(far_wall_m: float, partition_m: Optional[float] = None) -> Tuple[int, str]:
    """§2.3. The gate containing the far wall -- unless a partition is nearer.

    Returns ``(gate, why)``. Range you do not need is range that costs you a
    false positive, so a thin partition inside the room's depth pulls the max
    gate to ``gate(partition) - 1``: short of the wall, not at it.
    """
    wall_gate = gate_of(far_wall_m)
    if partition_m is None:
        return wall_gate, f"far wall at {far_wall_m:.2f} m is gate {wall_gate}"
    partition_gate = gate_of(partition_m)
    if partition_m < far_wall_m or partition_gate >= wall_gate:
        gate = max(0, partition_gate - 1)
        return (
            gate,
            f"thin partition at {partition_m:.2f} m is gate {partition_gate}; "
            f"max gate is one short of it (§2.3.4)",
        )
    return wall_gate, f"far wall at {far_wall_m:.2f} m is gate {wall_gate}"


def thresholds_for(
    baseline_moving: Sequence[float], baseline_still: Sequence[float], max_gate: int
) -> Tuple[List[float], List[float]]:
    """§2.4, verbatim, including the closed gates above ``max_gate``."""
    moving: List[float] = []
    still: List[float] = []
    for gate in range(GATE_COUNT):
        if gate > max_gate:
            moving.append(GATE_CLOSED)
            still.append(GATE_CLOSED)
            continue
        moving.append(max(float(baseline_moving[gate]) + THRESHOLD_MARGIN, MOVING_FLOOR))
        still.append(max(float(baseline_still[gate]) + THRESHOLD_MARGIN, STILL_FLOOR))
    return moving, still


@dataclass
class Readout:
    """One frame of the §2.1 live readout, straight off the shipped entities."""

    t: float
    presence: bool
    moving: bool
    still: bool
    moving_distance_cm: float
    still_distance_cm: float
    detection_distance_cm: float
    moving_energy: float
    still_energy: float
    pir: bool
    illuminance: Any = None
    temperature: Any = None
    humidity: Any = None

    def line(self) -> str:
        return (
            f"  t={self.t:6.0f}s  presence={'ON ' if self.presence else 'off'} "
            f"pir={'ON ' if self.pir else 'off'}  "
            f"move {self.moving_energy:3.0f}% @ {self.moving_distance_cm:4.0f}cm  "
            f"still {self.still_energy:3.0f}% @ {self.still_distance_cm:4.0f}cm  "
            f"det {self.detection_distance_cm:4.0f}cm"
        )


@dataclass
class ZoneConfig:
    """The §2.11 result for one node."""

    room: str
    mount: str
    mount_height_m: float
    far_wall_m: float
    partition_m: Optional[float]
    max_gate: int
    max_distance_cm: float
    absence_delay_s: float
    moving_threshold: List[float]
    still_threshold: List[float]
    baseline_moving: List[float]
    baseline_still: List[float]
    bleed_rooms: List[str]
    tuned_by: str
    tuned_at: str
    tests: Dict[str, str] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)

    def as_yaml(self, node: str) -> str:
        """The block that goes into the device config, baselines and all.

        The baselines are what make the next engineer's life possible: without
        them the thresholds are magic numbers (§2.11).
        """
        def row(values: Sequence[float]) -> str:
            return "[" + ", ".join(f"{value:.0f}" for value in values) + "]"

        lines = [
            f"{node}:",
            f"  room: {self.room}",
            f"  mount: {self.mount}",
            f"  mount_height_m: {self.mount_height_m}",
            f"  boresight_to_far_wall_m: {self.far_wall_m}",
        ]
        if self.partition_m is not None:
            lines.append(f"  thin_partition_m: {self.partition_m}")
        lines.extend(
            [
                f"  mmwave_max_distance_cm: {self.max_distance_cm:.0f}    "
                f"# gate {self.max_gate}",
                f"  absence_delay_s: {self.absence_delay_s:.0f}",
                f"  moving_threshold: {row(self.moving_threshold)}",
                f"  still_threshold:  {row(self.still_threshold)}",
                f"  bleed_rooms: {self.bleed_rooms}",
                f"  baseline_moving:  {row(self.baseline_moving)}",
                f"  baseline_still:   {row(self.baseline_still)}",
                f"  tuned_by: {self.tuned_by!r}",
                f"  tuned_at: {self.tuned_at!r}",
                "  tests: {"
                + ", ".join(f"{name}: {result}" for name, result in self.tests.items())
                + "}",
            ]
        )
        lines.extend(f"  # {note}" for note in self.notes)
        return "\n".join(lines)


class RadarSite:
    """What §2 needs from a room: a live readout, and people to put in it."""

    label = "abstract"
    #: Steps this site can genuinely exercise. A step outside this set is
    #: recorded as ``not_exercised`` -- never as ``pass``. Silence beats a wrong
    #: number applies to test results too.
    can: Tuple[str, ...] = ()

    def readout(self) -> Readout:
        raise NotImplementedError

    def advance(self, seconds: float) -> None:
        raise NotImplementedError

    def apply(self, config: "ZoneConfig") -> None:
        raise NotImplementedError

    def place(self, room: Optional[str], *, distance_cm: Optional[float] = None,
              moving: bool = False) -> None:
        raise NotImplementedError

    def stir(self) -> None:
        """The person in the room keeps moving.

        A no-op on a live site: the helper was told to walk for sixty seconds
        and is walking. The simulator has to be told each second, because a body
        that stopped being told falls out of the module's Doppler window after
        two seconds and the walk half of §2.7 would silently become a second
        sit.
        """

    def now(self) -> str:
        raise NotImplementedError

    def close(self) -> None:
        pass


class SimulatedRadarSite(RadarSite):
    """``bed1`` of the reference house: 4.2 m deep, thin partition to ``bed2``.

    That geometry is not incidental -- it is the one §2.7 is written about, and
    it is the failure this product is most often returned for. A helper walking
    in ``bed2`` produces a genuine still return past the partition here, so the
    bleed step is measured rather than assumed.
    """

    label = "simulator (reference house, bed1/bed2 thin partition)"
    can = ("empty_hold", "bleed", "still_hold", "latency")

    def __init__(
        self,
        node: str = "presence_bed1",
        *,
        house: str = "default",
        seed: int = 3,
    ) -> None:
        from sim.clock import VirtualClock
        from sim.devices import DEVICE_TYPES
        from sim.world import World

        self.clock = VirtualClock()
        self.world = World.from_house(house, self.clock, seed=seed)
        self.world.start()
        spec = dict((self.world.config.get("devices") or {}).get(node) or {})
        if spec.get("type") != "presence":
            raise CalibrationError(
                f"house {house!r} has no presence node called {node!r}; "
                f"have {sorted(n for n, s in (self.world.config.get('devices') or {}).items() if (s or {}).get('type') == 'presence')}"
            )
        self.node_name = node
        self.room = str(spec["room"])
        self.device = DEVICE_TYPES["presence"](node, self.world, config=spec)
        self.world.register_device(self.device)
        self._t0 = self.clock.monotonic()
        # Everybody out: §2.2 starts with an empty room and an empty house.
        for person in list(self.world.people.values()):
            person.move_to(None, at=self.clock.now)
        self._helper = "helper"

    # ---------------------------------------------------------------- site

    def readout(self) -> Readout:
        api = self.device.api

        def state(object_id: str) -> Any:
            return api.entity(object_id).state

        def number(object_id: str) -> float:
            value = state(object_id)
            return 0.0 if not isinstance(value, (int, float)) else float(value)

        return Readout(
            t=self.clock.monotonic() - self._t0,
            presence=bool(state("mmwave_presence")),
            moving=bool(state("mmwave_moving")),
            still=bool(state("mmwave_still")),
            moving_distance_cm=number("mmwave_moving_distance"),
            still_distance_cm=number("mmwave_still_distance"),
            detection_distance_cm=number("mmwave_detection_distance"),
            moving_energy=number("mmwave_moving_energy"),
            still_energy=number("mmwave_still_energy"),
            pir=bool(state("pir")),
            illuminance=state("illuminance"),
            temperature=state("temperature"),
            humidity=state("humidity"),
        )

    def advance(self, seconds: float) -> None:
        self.clock.advance(seconds)

    def apply(self, config: ZoneConfig) -> None:
        """Load the candidate configuration onto the node.

        On real hardware the per-gate table is written by the ld2410 component
        from the device YAML, i.e. by a reflash. The simulator models the module
        as one moving/still sensitivity pair rather than nine, so the most
        sensitive in-range gate value is what goes on: it can only make the node
        *more* willing to report, never less, so nothing here can make an
        acceptance step pass that would fail on the real part. The per-gate
        table is evaluated by this tool against the raw energies either way.
        """
        in_range_moving = config.moving_threshold[: config.max_gate + 1] or [MOVING_FLOOR]
        in_range_still = config.still_threshold[: config.max_gate + 1] or [STILL_FLOOR]
        self.device.max_distance_cm = config.max_distance_cm
        self.device.moving_threshold = min(in_range_moving)
        self.device.still_threshold = min(in_range_still)

    def place(
        self,
        room: Optional[str],
        *,
        distance_cm: Optional[float] = None,
        moving: bool = False,
    ) -> None:
        occupancy = self.world.occupancy
        if self._helper not in occupancy.people:
            from sim.world.occupancy import Person

            occupancy.add(Person(name=self._helper))
        person = occupancy.person(self._helper)
        person.move_to(room, at=self.clock.now)
        if room is not None and distance_cm is not None:
            # The tape measure. §2.8 tunes against the positions a person
            # actually occupies, which the engineer measures rather than guesses.
            person.distance_cm = float(distance_cm)
        if room is not None and not moving:
            person.settle(at=self.clock.now)

    def stir(self) -> None:
        occupancy = self.world.occupancy
        if self._helper in occupancy.people:
            person = occupancy.person(self._helper)
            where = person.room
            distance = person.distance_cm
            person.stir(at=self.clock.now)
            if where is not None:
                person.distance_cm = distance

    def now(self) -> str:
        return self.clock.now.isoformat()

    def close(self) -> None:
        self.world.stop()


# ------------------------------------------------------------ the §2 procedure


def _presence_from(readout: Readout, moving_t: Sequence[float], still_t: Sequence[float]) -> bool:
    """Would the candidate parameter set call this frame occupied?

    Evaluated tool-side from the raw energies and the reported ranges, because
    the shipped LD2410 entity set publishes one moving energy, one still energy
    and three distances -- there is no per-gate energy entity to read (§2.1's
    correction note). Binning by ``gate(distance)`` is what those entities
    allow, and it is what the module itself does internally.
    """
    moving_gate = gate_of(readout.moving_distance_cm / 100.0)
    still_gate = gate_of(readout.still_distance_cm / 100.0)
    moving_hit = readout.moving_distance_cm > 0 and readout.moving_energy > moving_t[moving_gate]
    still_hit = readout.still_distance_cm > 0 and readout.still_energy > still_t[still_gate]
    return bool(moving_hit or still_hit)


def _watch(
    site: RadarSite,
    seconds: float,
    *,
    live: Optional[Callable[[str], None]] = None,
    step: float = 1.0,
    walking: bool = False,
) -> List[Readout]:
    """Sample the live readout for ``seconds``, printing it as it goes."""
    frames: List[Readout] = []
    taken = 0.0
    while taken < seconds - 1e-9:
        if walking:
            site.stir()
        site.advance(step)
        taken += step
        frame = site.readout()
        frames.append(frame)
        if live is not None:
            live(frame.line())
    return frames


def run_mmwave(
    site: RadarSite,
    *,
    node: str,
    far_wall_m: float,
    partition_m: Optional[float],
    positions_cm: Sequence[float],
    bleed_room: Optional[str] = None,
    bleed_distance_cm: float = 100.0,
    mount: str = "wall",
    mount_height_m: float = 1.35,
    room_type: str = "bedroom",
    tuned_by: str = "",
    log: Callable[[str], None] = print,
    live: bool = False,
) -> Tuple[ZoneConfig, List[Check]]:
    """§2.2 -> §2.9, in order, with the live readout on ``--live``.

    Returns the §2.11 configuration and the acceptance results. A step the site
    cannot exercise is recorded as ``not_exercised``; it is never recorded as a
    pass, and the caller's exit code says so.
    """
    live_out: Optional[Callable[[str], None]] = log if live else None
    checks: List[Check] = []
    notes: List[str] = []

    # §2.2 -- empty-room baseline. Per-gate maxima, binned by reported range.
    log(f"  §2.2 empty-room baseline, {BASELINE_S:.0f}s")
    baseline_moving = [0.0] * GATE_COUNT
    baseline_still = [0.0] * GATE_COUNT
    events = 0
    for frame in _watch(site, BASELINE_S, live=live_out):
        if frame.moving_distance_cm > 0:
            gate = gate_of(frame.moving_distance_cm / 100.0)
            baseline_moving[gate] = max(baseline_moving[gate], frame.moving_energy)
        if frame.still_distance_cm > 0:
            gate = gate_of(frame.still_distance_cm / 100.0)
            baseline_still[gate] = max(baseline_still[gate], frame.still_energy)
        events += 1 if frame.presence else 0
    checks.append(
        Check(
            "§2.2 baseline",
            events == 0,
            f"{events} presence event(s) in an empty room with factory defaults. "
            "Something is moving in the room or through a wall; find it before "
            "configuring anything."
            if events
            else "quiet for the full 60 s",
        )
    )
    log(f"       baseline moving {[f'{v:.0f}' for v in baseline_moving]}")
    log(f"       baseline still  {[f'{v:.0f}' for v in baseline_still]}")
    if not any(baseline_moving) and not any(baseline_still):
        notes.append(
            "the baseline is all zeros: this site returned nothing at all in 60 s. "
            "A real room does not do that -- expect non-zero baselines on hardware, "
            "and thresholds above the §2.4 floors of 20/25."
        )
        log(f"       NOTE {notes[-1]}")

    # §2.7's diagnostic half, taken BEFORE anything is changed: does this room
    # bleed as found? A step that only ever runs after the fix cannot tell the
    # difference between "the fix worked" and "there was never anything there".
    # This is an observation, not an acceptance line -- the acceptance trials
    # below run against the single tuned parameter set, as §2.8 requires.
    as_found_bleed = 0
    as_found_ranges: List[float] = []
    if bleed_room and "bleed" in site.can:
        site.place(bleed_room, distance_cm=bleed_distance_cm, moving=False)
        for frame in _watch(site, BLEED_STILL_S, live=live_out):
            if frame.presence:
                as_found_bleed += 1
                as_found_ranges.append(max(frame.still_distance_cm, frame.moving_distance_cm))
        site.place(None)
        site.advance(5.0)
        if as_found_bleed:
            log(
                f"  §2.7 as-found probe: {as_found_bleed} frame(s) of presence with a "
                f"helper in {bleed_room}, at "
                f"{min(as_found_ranges):.0f}-{max(as_found_ranges):.0f} cm -- past the "
                f"{(partition_m or far_wall_m) * 100:.0f} cm partition, so it is bleed "
                "by definition (§2.7)"
            )
        else:
            log(
                f"  §2.7 as-found probe: no bleed from {bleed_room} even before tuning"
            )

    # §2.3 -- maximum distance.
    max_gate, why = max_gate_for(far_wall_m, partition_m)
    max_distance_cm = (max_gate + 1) * GATE_M * 100.0
    log(f"  §2.3 max gate {max_gate} ({max_distance_cm:.0f} cm): {why}")
    if partition_m is not None and max_distance_cm < far_wall_m * 100.0:
        shortfall = far_wall_m * 100.0 - max_distance_cm
        notes.append(
            f"the max gate stops {shortfall:.0f} cm short of the far wall, because "
            "the far wall is the thin partition. A person against that wall will "
            "not be seen -- §2.7 fix 3 (re-aim at masonry) is the only real answer "
            "if that position matters. Say so at handover."
        )
        log(f"       NOTE {notes[-1]}")

    # §2.4 -- per-gate sensitivity.
    moving_t, still_t = thresholds_for(baseline_moving, baseline_still, max_gate)
    log(f"  §2.4 moving thresholds {[f'{v:.0f}' for v in moving_t]}")
    log(f"       still  thresholds {[f'{v:.0f}' for v in still_t]}")
    if as_found_bleed:
        notes.append(
            f"as found, a helper in {bleed_room} registered {as_found_bleed} frames of "
            f"presence at {min(as_found_ranges):.0f}-{max(as_found_ranges):.0f} cm; "
            f"the max gate above is §2.7 fix 1 and the trials below re-measure it"
        )

    absence_delay = ABSENCE_DELAY_S.get(room_type, ABSENCE_DELAY_S["lighting"])
    config = ZoneConfig(
        room=getattr(site, "room", ""),
        mount=mount,
        mount_height_m=mount_height_m,
        far_wall_m=far_wall_m,
        partition_m=partition_m,
        max_gate=max_gate,
        max_distance_cm=max_distance_cm,
        absence_delay_s=absence_delay,
        moving_threshold=moving_t,
        still_threshold=still_t,
        baseline_moving=baseline_moving,
        baseline_still=baseline_still,
        bleed_rooms=[bleed_room] if bleed_room else [],
        tuned_by=tuned_by,
        tuned_at=site.now(),
        notes=notes,
    )
    # Everything below is measured against this one parameter set, and §2.8 is
    # explicit that a set which passes the steps one at a time with edits in
    # between has not passed anything.
    site.apply(config)

    # §2.5 -- empty-room hold, three consecutive trials.
    log(f"  §2.5 empty-room hold, {HOLD_TRIALS} x {HOLD_TEST_S:.0f}s")
    hold_events = 0
    for trial in range(HOLD_TRIALS):
        frames = _watch(site, HOLD_TEST_S, live=live_out)
        trial_events = sum(1 for f in frames if _presence_from(f, moving_t, still_t))
        hold_events += trial_events
        log(f"       trial {trial + 1}: {trial_events} event(s)")
    checks.append(
        Check(
            "§2.5 empty hold",
            hold_events == 0,
            f"{hold_events} presence event(s) across {HOLD_TRIALS} trials "
            "(any single event fails the step)",
        )
    )

    # §2.6 -- air movement. A fan in the beam is a genuinely moving object, and
    # no site that cannot produce one may report this as a pass.
    if "air_movement" in site.can:  # pragma: no cover - no such site yet
        frames = _watch(site, AIR_TEST_S, live=live_out)
        air_events = sum(1 for f in frames if _presence_from(f, moving_t, still_t))
        checks.append(
            Check("§2.6 air movement", air_events == 0, f"{air_events} event(s) with fan and AC on max")
        )
    else:
        checks.append(
            Check(
                "§2.6 air movement",
                False,
                "NOT EXERCISED -- this site models no fan or AC discharge in the "
                "beam, so there is nothing to test against. Run it on site: a "
                "failure here is aim, not thresholds.",
            )
        )

    # §2.7 -- neighbour bleed-through, with a helper across the partition.
    if bleed_room and "bleed" in site.can:
        log(f"  §2.7 bleed-through, helper in {bleed_room}, {BLEED_TRIALS} trials")
        bleed_events = 0
        bleed_ranges: List[float] = []
        for trial in range(BLEED_TRIALS):
            site.place(bleed_room, distance_cm=bleed_distance_cm, moving=True)
            walk = _watch(site, BLEED_WALK_S, live=live_out, walking=True)
            site.place(bleed_room, distance_cm=bleed_distance_cm, moving=False)
            sit = _watch(site, BLEED_STILL_S, live=live_out)
            for frame in walk + sit:
                if _presence_from(frame, moving_t, still_t):
                    bleed_events += 1
                    bleed_ranges.append(max(frame.still_distance_cm, frame.moving_distance_cm))
            log(f"       trial {trial + 1}: running total {bleed_events} event(s)")
        site.place(None)
        detail = (
            f"{bleed_events} event(s) with a helper next door "
            f"(as found, before tuning: {as_found_bleed})"
        )
        if bleed_ranges:
            detail += (
                f"; ranges {min(bleed_ranges):.0f}-{max(bleed_ranges):.0f} cm, and a "
                f"target beyond {far_wall_m * 100:.0f} cm is bleed by definition -- "
                "there is no floor out there to stand on (§2.7)"
            )
        checks.append(Check("§2.7 bleed-through", bleed_events == 0, detail))
    else:
        checks.append(
            Check(
                "§2.7 bleed-through",
                False,
                "NOT EXERCISED -- no adjacent room named with --bleed-room",
            )
        )

    # §2.8 -- stationary hold, per position. The counter-test: everything above
    # rewards insensitivity and this is what stops the node being tuned useless.
    room = getattr(site, "room", "")
    for distance_cm in positions_cm:
        gate = gate_of(distance_cm / 100.0)
        site.place(room, distance_cm=distance_cm, moving=False)
        frames = _watch(site, STILL_HOLD_S, live=live_out)
        held = sum(1 for f in frames if _presence_from(f, moving_t, still_t))
        clear = sum(
            1 for f in frames if f.still_energy >= still_t[gate] + STILL_HOLD_MARGIN
        )
        dropouts = len(frames) - held
        fraction = clear / len(frames) if frames else 0.0
        checks.append(
            Check(
                f"§2.8 still hold @ {distance_cm:.0f}cm",
                dropouts == 0 and fraction >= STILL_HOLD_FRACTION,
                f"gate {gate}: {dropouts} dropout(s) in {len(frames)} samples, "
                f"{fraction * 100:.1f} % of samples clear "
                f"still_threshold[{gate}]+{STILL_HOLD_MARGIN:.0f} "
                f"(needs 0 dropouts and >= {STILL_HOLD_FRACTION * 100:.0f} %)",
            )
        )
        site.place(None)

    # §2.9 -- entry latency. Walk in and see how long presence takes.
    site.place(room, distance_cm=positions_cm[0] if positions_cm else 200.0, moving=True)
    frames = _watch(site, 10.0, live=live_out)
    detected_at: Optional[float] = None
    pir_at: Optional[float] = None
    for index, frame in enumerate(frames, start=1):
        if detected_at is None and _presence_from(frame, moving_t, still_t):
            detected_at = float(index)
        if pir_at is None and frame.pir:
            pir_at = float(index)
    checks.append(
        Check(
            "§2.9 entry latency",
            detected_at is not None and detected_at <= ENTRY_LATENCY_S,
            f"presence after {detected_at}s (limit {ENTRY_LATENCY_S}s)",
        )
    )
    checks.append(
        Check(
            "§2.9 PIR latency",
            pir_at is not None and pir_at <= PIR_LATENCY_S,
            f"pir after {pir_at}s (limit {PIR_LATENCY_S}s)",
        )
    )
    site.place(None)

    config.tests = {
        "empty_hold": _verdict(checks, "§2.5"),
        "air_movement": _verdict(checks, "§2.6"),
        "bleed": _verdict(checks, "§2.7"),
        "still_hold": _verdict(checks, "§2.8"),
        "latency": _verdict(checks, "§2.9"),
    }
    return config, checks


def _verdict(checks: Sequence[Check], prefix: str) -> str:
    relevant = [check for check in checks if check.name.startswith(prefix)]
    if not relevant:
        return "not_run"
    if any("NOT EXERCISED" in check.detail for check in relevant):
        return "not_exercised"
    return "pass" if all(check.ok for check in relevant) else "fail"


# ====================================================================== CLI


def _print_checks(checks: Sequence[Check], log: Callable[[str], None] = print) -> bool:
    for check in checks:
        log(check.render())
    return all(check.ok for check in checks)


def _cmd_constants(args: argparse.Namespace) -> int:
    problems = check_schematic_constants(
        shunt_mohm=args.shunt,
        r1_kohm=args.r1,
        r2_kohm=args.r2,
        vref=args.vref,
        legacy_mode=args.legacy_mode,
    )
    if problems:
        print("calibrate: REFUSED -- these constants cannot describe a real board:")
        for problem in problems:
            print(f"  - {problem}")
        return 2
    derived = derive_constants(args.shunt, args.r1, args.r2, args.vref)
    print(
        f"legacy_mode: false  resistor_shunt: {args.shunt}  "
        f"resistor_one: {args.r1}  resistor_two: {args.r2}"
    )
    for key in ("uref", "iref", "pref", "eref"):
        print(f"  {key:5s} {derived[key]:16.3f}")
    print(
        "  (verify against the firmware with: "
        "esphome config <device>.yaml | grep voltage_reference)"
    )
    return 0


def _cmd_bl0940(args: argparse.Namespace) -> int:
    if not args.simulator:
        print(
            "calibrate: only --simulator is implemented in this phase. A live bench "
            "subclasses Bench: switch the load bank, read the DUT over the native "
            "API and the analyser over USB. Everything above that seam -- the "
            "sequence, the arithmetic, the acceptance table and the refusals -- is "
            "already exercised here.",
            file=sys.stderr,
        )
        return 2
    bench = SimulatedBench(
        meter=args.meter,
        internal_temp_rise_c=args.internal_temp_rise,
        waveform=args.waveform,
    )
    print(f"calibrate: bench = {bench.label}")
    try:
        record = run_bl0940(
            bench,
            serial=args.serial,
            meter=args.meter,
            shunt_mohm=args.shunt,
            r1_kohm=args.r1,
            r2_kohm=args.r2,
            vref=args.vref,
            legacy_mode=args.legacy_mode,
            operator=args.operator,
            reference={
                "instrument": args.reference,
                "serial": args.reference_serial,
                "cal_due": args.reference_cal_due,
            },
            board_lot=args.board_lot,
            ct_lot=args.ct_lot,
        )
    except CalibrationError as exc:
        print(f"calibrate: REFUSED\n  {exc}", file=sys.stderr)
        return 2
    finally:
        bench.close()

    print()
    checks = [Check(c["name"], c["ok"], c["detail"]) for c in record["checks"]]
    ok = _print_checks(checks)
    print()
    print(f"  constants  {record['constants']}")
    print(f"  residuals  {record['residuals_pct']}")
    print(f"  result     {record['result']}")

    directory = Path(args.records) if args.records else RECORDS_DIR
    path = write_record(record, directory=directory)
    print(f"  record     {path}")
    # The committed records directory is a claim about boards that exist, and
    # the enclosure's QR code resolves to the file. Say so at the moment it is
    # written rather than leaving it to `check-records` to find later, when the
    # person who ran this is no longer at the keyboard.
    if bench.simulated and directory.resolve() == RECORDS_DIR.resolve():
        print(
            "  WARNING    this is a simulator record in the committed records "
            "directory. It describes a model, not this serial: delete it, or "
            "re-run with --records <scratch dir>. check-records refuses it."
        )
    if ok:
        print()
        print("  firmware trim (on top of the resistor block, never instead of it):")
        points = [
            Point(
                id=p["id"],
                ref_v=p.get("ref_v"),
                ref_a=p.get("ref_a"),
                ref_w=p.get("ref_w"),
                raw_v=p.get("raw_v"),
                raw_a=p.get("raw_a"),
                raw_w=p.get("raw_w"),
            )
            for p in record["points"]
        ]
        print(calibrate_linear_yaml(points, fit_constants(points)))
    return 0 if ok else 1


def _cmd_mmwave(args: argparse.Namespace) -> int:
    if not args.simulator:
        print(
            "calibrate: only --simulator is implemented in this phase. A live site "
            "subclasses RadarSite: read the node's entities over the native API and "
            "prompt the engineer for each step.",
            file=sys.stderr,
        )
        return 2
    site = SimulatedRadarSite(args.node, house=args.house)
    print(f"calibrate: site = {site.label}")
    positions = [float(v) for v in str(args.positions).split(",") if v.strip()]
    try:
        config, checks = run_mmwave(
            site,
            node=args.node,
            far_wall_m=args.far_wall,
            partition_m=args.partition,
            positions_cm=positions,
            bleed_room=args.bleed_room,
            bleed_distance_cm=args.bleed_distance,
            mount=args.mount,
            mount_height_m=args.mount_height,
            room_type=args.room_type,
            tuned_by=args.tuned_by,
            live=args.live,
        )
    except CalibrationError as exc:
        print(f"calibrate: REFUSED\n  {exc}", file=sys.stderr)
        return 2
    finally:
        site.close()

    print()
    _print_checks(checks)
    print()
    print(config.as_yaml(args.node))

    not_exercised = [c for c in checks if "NOT EXERCISED" in c.detail]
    failed = [c for c in checks if not c.ok and c not in not_exercised]
    if failed:
        print()
        print(
            "  The configuration is only accepted when ONE parameter set passes "
            "§2.5, §2.6 and §2.7 together (§2.8). Editing between steps and "
            "re-running them one at a time has not passed anything."
        )
        return 1
    if not_exercised:
        print()
        print(
            f"  {len(not_exercised)} step(s) could not be exercised here and are "
            "recorded as not_exercised, never as pass. They have to be run on site "
            "before handover."
        )
        return 3
    return 0


def _cmd_check_records(args: argparse.Namespace) -> int:
    directory = Path(args.directory) if args.directory else RECORDS_DIR
    files = sorted(directory.glob("*.json"))
    if not files:
        print(f"check-records: no records in {directory}")
        return 0
    # The committed directory is a claim about boards that exist -- the QR code
    # on an enclosure resolves to a file in it. Anywhere else is a rehearsal, and
    # a simulator record there is the expected output rather than a problem.
    filed = directory.resolve() == RECORDS_DIR.resolve()
    problems: List[str] = []
    simulated: List[str] = []
    for path in files:
        try:
            record = json.loads(path.read_text())
        except ValueError as exc:
            problems.append(f"{path.name}: not valid JSON ({exc})")
            continue
        found = check_record(record)
        bench = record.get("bench") or {}
        if bench.get("simulated"):
            simulated.append(path.name)
            note = (
                f"{record.get('serial', path.stem)}: written by "
                f"{bench.get('source', 'a simulator')} and not by a bench, so its "
                "constants describe a model and not this board. A --simulator run "
                "rehearses the procedure; it is not a calibration and cannot be "
                "filed as one."
            )
            if filed:
                found = list(found) + [note]
            else:
                print(f"  SIM   {path.name}")
                print(f"        {note}")
        problems.extend(found)
        if path.name not in simulated or filed:
            print(f"  {'FAIL' if found else 'OK  '}  {path.name}")
    print()
    if problems:
        print(f"check-records: {len(problems)} problem(s)")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print(f"check-records: {len(files)} record(s) consistent with their own points")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="calibrate.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_resistors(target: argparse.ArgumentParser) -> None:
        target.add_argument("--shunt", type=float, default=5.0, help="mΩ (CT equivalent)")
        target.add_argument("--r1", type=float, default=DATASHEET_R1_KOHM, help="kΩ, the SMALL leg")
        target.add_argument("--r2", type=float, default=DATASHEET_R2_KOHM, help="kΩ, to live")
        target.add_argument("--vref", type=float, default=VREF_DEFAULT)
        target.add_argument("--legacy-mode", action="store_true")

    constants = sub.add_parser("constants", help="derive and sanity-check §1.0 constants")
    add_resistors(constants)
    constants.set_defaults(func=_cmd_constants)

    bench = sub.add_parser("bl0940", help="run the §1 bench sequence")
    bench.add_argument("--serial", required=True)
    bench.add_argument("--meter", default="a", choices=["a", "b"])
    add_resistors(bench)
    bench.add_argument("--operator", default="")
    bench.add_argument("--reference", default="", help="reference analyser make/model")
    bench.add_argument("--reference-serial", default="")
    bench.add_argument("--reference-cal-due", default="", help="YYYY-MM-DD")
    bench.add_argument("--board-lot", default="")
    bench.add_argument("--ct-lot", default="")
    bench.add_argument("--internal-temp-rise", type=float, default=11.2)
    bench.add_argument("--waveform", default="sine", choices=["sine", "modified_sine"])
    bench.add_argument("--records", help="where records are written")
    bench.add_argument("--simulator", action="store_true")
    bench.set_defaults(func=_cmd_bl0940)

    zone = sub.add_parser("mmwave", help="run the §2 zone-tuning procedure")
    zone.add_argument("--node", default="presence_bed1")
    zone.add_argument("--house", default="default")
    zone.add_argument("--far-wall", type=float, required=True, help="metres, tape-measured")
    zone.add_argument("--partition", type=float, default=None, help="metres to a thin partition")
    zone.add_argument("--positions", default="200,300", help="cm, positions a person occupies")
    zone.add_argument("--bleed-room", default=None)
    zone.add_argument(
        "--bleed-distance",
        type=float,
        default=100.0,
        help="cm the helper stands into the next room, measured from the partition",
    )
    zone.add_argument("--mount", default="wall", choices=["wall", "ceiling"])
    zone.add_argument("--mount-height", type=float, default=1.35)
    zone.add_argument("--room-type", default="bedroom", choices=["bedroom", "lighting"])
    zone.add_argument("--tuned-by", default="")
    zone.add_argument("--live", action="store_true", help="print the §2.1 live readout")
    zone.add_argument("--simulator", action="store_true")
    zone.set_defaults(func=_cmd_mmwave)

    checker = sub.add_parser("check-records", help="re-derive every record from its points")
    checker.add_argument("directory", nargs="?")
    checker.set_defaults(func=_cmd_check_records)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except CalibrationError as exc:
        print(f"calibrate: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
