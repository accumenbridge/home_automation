"""tools/calibrate.py, against the simulator and against the numbers in the doc.

Two things are being held down here.

**The arithmetic is the document's arithmetic.** ``derive_constants`` is checked
against the four figures printed in ``docs/calibration.md`` §1.7, the gate table
against §2, the thresholds against §2.4 and the acceptance limits against §1.5.
If this file and the document ever disagree, the document is right.

**The refusals actually refuse.** A tool that computes a beautiful set of
constants and then writes one that scales voltage by 3823 is worse than no tool,
because it puts a signature on the error. Every refusal below is tested for the
thing it must NOT do -- write a record, emit a filter block, certify a board --
rather than only for the exception it raises.
"""

from __future__ import annotations

import json

import pytest

import calibrate
from calibrate import (
    DATASHEET_R1_KOHM,
    DATASHEET_R2_KOHM,
    GAIN_BAND,
    CalibrationError,
    Check,
    Fit,
    ImplausibleConstants,
    Point,
    SimulatedBench,
    SimulatedRadarSite,
    acceptance,
    calibrate_linear_yaml,
    check_record,
    check_schematic_constants,
    derive_constants,
    fit_constants,
    gate_of,
    main,
    max_gate_for,
    residuals_pct,
    run_bl0940,
    run_mmwave,
    thresholds_for,
    write_record,
)

REFERENCE = {
    "instrument": "Yokogawa WT310E",
    "serial": "91K812345",
    "cal_due": "2026-09-30",
}


def quiet(_line: str) -> None:
    """Swallow the procedure's running commentary during a test."""


# ================================================================ §1.0 constants


def test_the_derived_constants_are_the_ones_in_the_document():
    """docs/calibration.md §1.7 records uref 17158.9 / iref 1330065.7 /
    pref 3565.523 / eref 30603.134 for the DB module's 5 mΩ / 0.51 / 1950."""
    derived = derive_constants(5.0, DATASHEET_R1_KOHM, DATASHEET_R2_KOHM)
    assert derived["uref"] == pytest.approx(17158.9, abs=0.1)
    assert derived["iref"] == pytest.approx(1330065.7, abs=0.1)
    assert derived["pref"] == pytest.approx(3565.523, abs=0.001)
    assert derived["eref"] == pytest.approx(30603.134, abs=0.001)


def test_the_datasheet_ordering_is_accepted():
    assert check_schematic_constants(
        shunt_mohm=5.0, r1_kohm=DATASHEET_R1_KOHM, r2_kohm=DATASHEET_R2_KOHM
    ) == []


def test_swapping_the_divider_legs_is_refused_and_the_factor_is_3823():
    """The error that shipped once already: R1 and R2 the wrong way round."""
    swapped = derive_constants(5.0, DATASHEET_R2_KOHM, DATASHEET_R1_KOHM)
    ratio = swapped["uref"] / derive_constants(5.0, DATASHEET_R1_KOHM, DATASHEET_R2_KOHM)["uref"]
    assert ratio == pytest.approx(3823.5, rel=1e-3)

    problems = check_schematic_constants(
        shunt_mohm=5.0, r1_kohm=DATASHEET_R2_KOHM, r2_kohm=DATASHEET_R1_KOHM
    )
    assert problems
    assert any("SMALL leg" in problem for problem in problems)


def test_legacy_mode_is_refused_by_name():
    problems = check_schematic_constants(
        shunt_mohm=5.0,
        r1_kohm=DATASHEET_R1_KOHM,
        r2_kohm=DATASHEET_R2_KOHM,
        legacy_mode=True,
    )
    assert any("legacy_mode" in problem and "1.92" in problem for problem in problems)


def test_an_impossible_shunt_is_refused():
    assert check_schematic_constants(
        shunt_mohm=5000.0, r1_kohm=DATASHEET_R1_KOHM, r2_kohm=DATASHEET_R2_KOHM
    )


def test_a_uref_outside_the_plausible_band_is_refused():
    """Ordering fine, magnitudes absurd: still not a real board."""
    problems = check_schematic_constants(shunt_mohm=5.0, r1_kohm=15.0, r2_kohm=120.0)
    assert any("Uref" in problem for problem in problems)


def test_zero_or_negative_constants_raise_rather_than_divide():
    with pytest.raises(ImplausibleConstants):
        derive_constants(0.0, 0.51, 1950.0)


# ==================================================================== §1.4 fit


def _doc_points():
    """The illustrative bench numbers from docs/calibration.md §1.7."""
    return [
        Point("P0", ref_w=0.0, raw_w=0.0, raw_a=0.0),
        Point("P0b", ref_w=5.1, raw_w=5.4, raw_a=0.024),
        Point("P1", ref_v=229.8, ref_a=0.870, ref_w=199.4, raw_v=232.1, raw_a=0.881, raw_w=203.6),
        Point("P2", ref_v=229.4, ref_a=8.703, ref_w=1996.0, raw_v=231.8, raw_a=8.792, raw_w=2038.0),
        Point("P3", ref_v=228.9, ref_a=13.09, ref_w=2996.0, raw_v=231.3, raw_a=13.22, raw_w=3059.0),
    ]


def test_the_fit_is_the_documented_arithmetic():
    """§1.4's formulae, applied to §1.7's illustrative points.

    Voltage and power land exactly on the constants §1.7 records: 229.4/231.8 =
    0.98965 and 1996.0/2038.0 = 0.97939.

    The current pair does **not**, and the difference is not this tool's: the
    two-point fit across §1.7's own P1/P2 gives gain_i = 0.99014 and
    offset_i = -0.00231, where the record prints 0.98988 and +0.0021. The
    document says those values are illustrative, and they are -- but a record
    whose constants do not fit its own points is exactly the process failure
    §1.7 asks the checker to catch, so this test asserts the arithmetic rather
    than the printed pair. Real records come off this tool and are consistent by
    construction; `check_record` would flag one that was not.
    """
    fit = fit_constants(_doc_points())
    assert fit.gain_v == pytest.approx(229.4 / 231.8, abs=1e-6)
    assert fit.gain_i == pytest.approx((8.703 - 0.870) / (8.792 - 0.881), abs=1e-6)
    assert fit.offset_i == pytest.approx(0.870 - fit.gain_i * 0.881, abs=1e-9)
    assert fit.gain_p == pytest.approx(1996.0 / 2038.0, abs=1e-6)
    # ... and those are the numbers §1.7 prints, for three of the four.
    assert round(fit.gain_v, 5) == 0.98965
    assert round(fit.gain_p, 5) == 0.97939


def test_the_fit_refuses_a_bench_that_did_not_change_load():
    points = _doc_points()
    p1 = [p for p in points if p.id == "P1"][0]
    p2 = [p for p in points if p.id == "P2"][0]
    p1.raw_a = p2.raw_a
    with pytest.raises(CalibrationError):
        fit_constants(points)


def test_residuals_are_computed_at_p1_and_p3():
    residuals = residuals_pct(_doc_points(), fit_constants(_doc_points()))
    assert set(residuals) == {"v_p1", "i_p1", "p_p1", "v_p3", "i_p3", "p_p3"}
    assert abs(residuals["v_p1"]) < 0.5


# ============================================================ §1.5 acceptance


def test_a_gain_of_192_is_named_as_legacy_mode():
    points = _doc_points()
    fit = Fit(gain_v=1.92, gain_i=1.0, offset_i=0.0, gain_p=1.92)
    checks = {check.name: check for check in acceptance(points, fit, temp_rise_c=10.0)}
    assert not checks["gain_v in band"].ok
    assert "legacy_mode" in checks["gain_v in band"].detail


def test_a_phase_error_is_caught_by_the_cross_check():
    """gain_p must be within 0.5 % of gain_v*gain_i or the channels disagree."""
    fit = Fit(gain_v=1.0, gain_i=1.0, offset_i=0.0, gain_p=1.02)
    checks = {c.name: c for c in acceptance(_doc_points(), fit, temp_rise_c=10.0)}
    assert not checks["gain_p vs gain_v*gain_i"].ok
    assert "phase" in checks["gain_p vs gain_v*gain_i"].detail


def test_a_missing_internal_temperature_is_a_failure_not_a_shrug():
    checks = {c.name: c for c in acceptance(_doc_points(), fit_constants(_doc_points()))}
    assert not checks["internal temp rise"].ok
    assert "not measured" in checks["internal temp rise"].detail


def test_anticreep_is_checked_in_both_directions():
    points = _doc_points()
    p0b = [p for p in points if p.id == "P0b"][0]
    p0b.raw_w = 0.0  # the threshold swallowed a real 5 W lamp
    checks = {c.name: c for c in acceptance(points, fit_constants(points), temp_rise_c=1.0)}
    assert not checks["anti-creep P0b"].ok


def test_a_reversed_ct_fails_on_sign():
    points = _doc_points()
    for point in points:
        if point.raw_w:
            point.raw_w = -point.raw_w
    checks = {c.name: c for c in acceptance(points, fit_constants(points), temp_rise_c=1.0)}
    assert not checks["sign"].ok
    assert "turn the CT around" in checks["sign"].detail


# ============================================================ §1 on the bench


def test_the_bench_sequence_passes_on_a_healthy_board(tmp_path):
    bench = SimulatedBench()
    try:
        record = run_bl0940(
            bench,
            serial="VYZ-DB-2026-000418",
            meter="a",
            shunt_mohm=5.0,
            r1_kohm=DATASHEET_R1_KOHM,
            r2_kohm=DATASHEET_R2_KOHM,
            operator="TSK",
            reference=REFERENCE,
            log=quiet,
        )
    finally:
        bench.close()

    assert record["result"] == "PASS"
    for name in ("gain_v", "gain_i", "gain_p"):
        assert GAIN_BAND[0] <= record["constants"][name] <= GAIN_BAND[1]
    assert abs(record["constants"]["offset_i"]) <= 0.05
    # Every §1.7 field is present, because a record missing one cannot be
    # reproduced later.
    for key in (
        "serial", "device_type", "mac", "firmware", "meter", "method", "operator",
        "date", "reference", "ambient_c", "supply_waveform", "bl0940", "points",
        "constants", "residuals_pct", "energy_check", "internal_temp_rise_c", "result",
    ):
        assert key in record, key
    assert record["bl0940"]["legacy_mode"] is False
    assert record["bl0940"]["derived"]["uref"] == pytest.approx(17158.9, abs=0.1)
    assert [p["id"] for p in record["points"]] == ["P0", "P0b", "P1", "P2", "P3"]

    path = write_record(record, directory=tmp_path)
    assert json.loads(path.read_text())["serial"] == "VYZ-DB-2026-000418"
    assert check_record(json.loads(path.read_text())) == []


def test_the_bench_measures_a_real_error_rather_than_asserting_one(tmp_path):
    """The DUT carries a known gain error; the fit has to find its inverse."""
    error = {"gain_v": 1.05, "gain_i": 0.97, "offset_i": 0.0, "gain_p": 1.05 * 0.97}
    bench = SimulatedBench(error=error, noise={})
    try:
        record = run_bl0940(
            bench,
            serial="VYZ-DB-2026-000501",
            meter="a",
            shunt_mohm=5.0,
            r1_kohm=DATASHEET_R1_KOHM,
            r2_kohm=DATASHEET_R2_KOHM,
            reference=REFERENCE,
            log=quiet,
        )
    finally:
        bench.close()
    assert record["constants"]["gain_v"] == pytest.approx(1 / 1.05, rel=2e-3)
    assert record["constants"]["gain_i"] == pytest.approx(1 / 0.97, rel=2e-3)
    assert record["result"] == "PASS"


def test_a_board_still_on_esphomes_default_constants_fails(tmp_path):
    """The 1.92x case: legacy_mode left at its default. The fit finds ~0.52 and
    the acceptance table refuses it rather than adopting it."""
    error = {"gain_v": 1.92, "gain_i": 1.0, "offset_i": 0.0, "gain_p": 1.92}
    bench = SimulatedBench(error=error, noise={})
    try:
        record = run_bl0940(
            bench,
            serial="VYZ-DB-2026-000502",
            meter="a",
            shunt_mohm=5.0,
            r1_kohm=DATASHEET_R1_KOHM,
            r2_kohm=DATASHEET_R2_KOHM,
            reference=REFERENCE,
            log=quiet,
        )
    finally:
        bench.close()
    assert record["result"] == "FAIL"
    assert record["constants"]["gain_v"] == pytest.approx(1 / 1.92, rel=1e-2)
    failed = [c["name"] for c in record["checks"] if not c["ok"]]
    assert "gain_v in band" in failed and "gain_p in band" in failed


def test_impossible_constants_stop_the_bench_before_a_single_measurement(tmp_path):
    """Nothing is measured, nothing is written, and no filter block exists."""
    bench = SimulatedBench()
    try:
        with pytest.raises(ImplausibleConstants):
            run_bl0940(
                bench,
                serial="VYZ-DB-2026-000503",
                meter="a",
                shunt_mohm=5.0,
                r1_kohm=DATASHEET_R2_KOHM,  # swapped
                r2_kohm=DATASHEET_R1_KOHM,
                reference=REFERENCE,
                log=quiet,
            )
    finally:
        bench.close()
    assert list(tmp_path.glob("*.json")) == []


def test_calibrating_on_an_inverter_supply_is_refused(tmp_path):
    """§1 rule 1. A calibration done on a modified sine wave is a fiction."""
    bench = SimulatedBench(waveform="modified_sine")
    try:
        assert bench.waveform() == "modified_sine"
        with pytest.raises(CalibrationError) as excinfo:
            run_bl0940(
                bench,
                serial="VYZ-DB-2026-000504",
                meter="a",
                shunt_mohm=5.0,
                r1_kohm=DATASHEET_R1_KOHM,
                r2_kohm=DATASHEET_R2_KOHM,
                reference=REFERENCE,
                log=quiet,
            )
    finally:
        bench.close()
    assert "modified" in str(excinfo.value)
    assert list(tmp_path.glob("*.json")) == []


def test_a_dut_publishing_nothing_is_a_board_fault_not_a_calibration(tmp_path):
    """§1.2.3: intermittent `unavailable` is the missing 4.7 kΩ pull-up on the
    BL0940 TX line. Fix the board; do not calibrate around it."""

    class DeadUartBench(SimulatedBench):
        def sample(self, count):
            return Point(id="?"), f"every one of {count} samples was unavailable"

    bench = DeadUartBench()
    try:
        with pytest.raises(CalibrationError) as excinfo:
            run_bl0940(
                bench,
                serial="VYZ-DB-2026-000507",
                meter="a",
                shunt_mohm=5.0,
                r1_kohm=DATASHEET_R1_KOHM,
                r2_kohm=DATASHEET_R2_KOHM,
                reference=REFERENCE,
                log=quiet,
            )
    finally:
        bench.close()
    assert "4.7" in str(excinfo.value)
    assert list(tmp_path.glob("*.json")) == []


def test_an_out_of_date_reference_certificate_is_refused():
    bench = SimulatedBench()
    try:
        with pytest.raises(CalibrationError) as excinfo:
            run_bl0940(
                bench,
                serial="VYZ-DB-2026-000505",
                meter="a",
                shunt_mohm=5.0,
                r1_kohm=DATASHEET_R1_KOHM,
                r2_kohm=DATASHEET_R2_KOHM,
                reference={**REFERENCE, "cal_due": "2020-01-01"},
                log=quiet,
            )
    finally:
        bench.close()
    assert "expired" in str(excinfo.value)


def test_no_reference_instrument_is_refused():
    bench = SimulatedBench()
    try:
        with pytest.raises(CalibrationError):
            run_bl0940(
                bench,
                serial="VYZ-DB-2026-000506",
                meter="a",
                shunt_mohm=5.0,
                r1_kohm=DATASHEET_R1_KOHM,
                r2_kohm=DATASHEET_R2_KOHM,
                reference={},
                log=quiet,
            )
    finally:
        bench.close()


def test_meter_b_is_calibrated_separately():
    """§1.5: two chips, two UARTs, two CTs. A shared result is not a result."""
    bench = SimulatedBench(meter="b")
    try:
        record = run_bl0940(
            bench,
            serial="VYZ-DB-2026-000418",
            meter="b",
            shunt_mohm=5.0,
            r1_kohm=DATASHEET_R1_KOHM,
            r2_kohm=DATASHEET_R2_KOHM,
            reference=REFERENCE,
            log=quiet,
        )
    finally:
        bench.close()
    assert record["meter"] == "b"
    assert record["result"] == "PASS"


# =============================================================== §1.7 records


def test_a_record_is_immutable(tmp_path):
    record = {"serial": "VYZ-DB-2026-000600"}
    write_record(record, directory=tmp_path)
    with pytest.raises(CalibrationError) as excinfo:
        write_record(record, directory=tmp_path)
    assert "immutable" in str(excinfo.value)


def _doc_record():
    """The §1.7 example record, which must check out."""
    points = _doc_points()
    fit = fit_constants(points)
    return {
        "serial": "VYZ-DB-2026-000418",
        "device_type": "db_module",
        "meter": "a",
        "date": "2026-03-14T11:22:05+05:30",
        "reference": REFERENCE,
        "supply_waveform": "sine",
        "bl0940": {
            "legacy_mode": False,
            "reference_voltage": 1.218,
            "resistor_shunt_mohm": 5.0,
            "resistor_one_kohm": 0.51,
            "resistor_two_kohm": 1950.0,
            "derived": {"uref": 17158.9, "iref": 1330065.7, "pref": 3565.523, "eref": 30603.134},
        },
        "points": [p.as_dict() for p in points],
        "constants": fit.as_dict(),
        "residuals_pct": residuals_pct(points, fit),
        "energy_check": {"minutes": 30, "ref_kwh": 1.0000, "dut_kwh": 1.0043},
        "internal_temp_rise_c": 11.2,
        "result": "PASS",
    }


def test_the_checker_accepts_a_consistent_record():
    record = _doc_record()
    # The document's own example fails its own energy line -- 1.0043 kWh against
    # a ±0.010 limit is fine, so this is a PASS -- and the checker agrees.
    assert check_record(record) == []


def test_the_checker_catches_a_record_whose_constants_do_not_fit_its_points():
    record = _doc_record()
    record["constants"]["gain_v"] = 1.0
    problems = check_record(record)
    assert any("gain_v" in problem for problem in problems)


def test_the_checker_catches_a_pass_that_should_not_have_been(tmp_path):
    """§1.7: a PASS with a residual outside §1.5 is a process failure and must
    be caught by the checker, not by a human reading the file."""
    record = _doc_record()
    for point in record["points"]:
        if point["id"] == "P3":
            point["raw_a"] = point["raw_a"] * 1.05  # 5 % out at P3
    problems = check_record(record)
    assert any("result is PASS" in problem for problem in problems)


def test_the_checker_catches_a_swapped_divider_in_an_old_record():
    record = _doc_record()
    record["bl0940"]["resistor_one_kohm"] = 1950.0
    record["bl0940"]["resistor_two_kohm"] = 0.51
    assert any("SMALL leg" in problem for problem in check_record(record))


def test_the_checker_catches_derived_constants_that_do_not_match_the_resistors():
    record = _doc_record()
    record["bl0940"]["derived"]["uref"] = 33000.0  # ESPHome's legacy figure
    assert any("uref" in problem for problem in check_record(record))


def test_the_checker_catches_an_expired_reference():
    record = _doc_record()
    record["reference"] = {**REFERENCE, "cal_due": "2025-01-01"}
    assert any("expired" in problem for problem in check_record(record))


def test_the_filter_block_is_raw_to_actual():
    points = _doc_points()
    block = calibrate_linear_yaml(points, fit_constants(points))
    assert "231.800 -> 229.400" in block
    assert "calibrate_linear" in block


# ================================================================ §2  mmWave


def test_the_gate_table_is_the_documented_one():
    """§2: 0.75 m per gate, gate(d) = floor(d / 0.75), nine gates."""
    assert gate_of(0.0) == 0
    assert gate_of(0.74) == 0
    assert gate_of(0.75) == 1
    assert gate_of(2.9) == 3
    assert gate_of(3.0) == 4
    assert gate_of(5.99) == 7
    assert gate_of(6.0) == 8
    assert gate_of(99.0) == 8


def test_the_max_gate_stops_short_of_a_thin_partition():
    """§2.3.4 and the §2.11 worked example: 3.9 m room, 3.2 m partition -> gate 3."""
    gate, why = max_gate_for(3.9, 3.2)
    assert gate == 3
    assert "partition" in why
    assert max_gate_for(3.9, None) == (5, "far wall at 3.90 m is gate 5")


def test_thresholds_follow_2_4_including_the_floors_and_the_closed_gates():
    baseline_moving = [22, 20, 18, 17, 16, 15, 15, 14, 14]
    baseline_still = [20, 18, 15, 14, 14, 13, 13, 12, 12]
    moving, still = thresholds_for(baseline_moving, baseline_still, max_gate=3)
    assert moving[:4] == [37.0, 35.0, 33.0, 32.0]
    assert still[:4] == [35.0, 33.0, 30.0, 29.0]
    assert moving[4:] == [100.0] * 5
    assert still[4:] == [100.0] * 5


def test_the_floors_stop_a_threshold_below_the_sensors_own_noise():
    moving, still = thresholds_for([0] * 9, [0] * 9, max_gate=8)
    assert moving[0] == 20.0
    assert still[0] == 25.0


def test_the_tuning_run_fixes_a_real_bleed_through(tmp_path, capsys):
    """bed1's far wall IS the thin partition to bed2 -- the §2.7 geometry.

    Measured, not assumed: the as-found configuration sees the helper next door,
    and the tuned one does not.
    """
    site = SimulatedRadarSite("presence_bed1")
    try:
        config, checks = run_mmwave(
            site,
            node="presence_bed1",
            far_wall_m=4.2,
            partition_m=4.2,
            positions_cm=[200.0, 300.0],
            bleed_room="bed2",
            tuned_by="RJ",
            log=quiet,
        )
    finally:
        site.close()

    by_name = {check.name: check for check in checks}
    assert config.max_gate == 4
    assert config.max_distance_cm == 375.0
    assert config.absence_delay_s == 120.0
    assert config.moving_threshold[5:] == [100.0] * 4

    # The bleed was real before tuning and gone after it.
    assert "before tuning: 60" in by_name["§2.7 bleed-through"].detail
    assert by_name["§2.7 bleed-through"].ok
    assert by_name["§2.5 empty hold"].ok
    assert by_name["§2.8 still hold @ 200cm"].ok
    assert by_name["§2.8 still hold @ 300cm"].ok
    assert by_name["§2.9 entry latency"].ok
    assert by_name["§2.9 PIR latency"].ok

    # A step this site cannot exercise is never reported as a pass.
    assert config.tests["air_movement"] == "not_exercised"
    assert not by_name["§2.6 air movement"].ok
    assert "NOT EXERCISED" in by_name["§2.6 air movement"].detail

    # The §2.11 block carries the baselines that justify the thresholds.
    block = config.as_yaml("presence_bed1")
    assert "mmwave_max_distance_cm: 375" in block
    assert "baseline_moving:" in block and "baseline_still:" in block
    assert "bleed_rooms: ['bed2']" in block
    assert "tuned_by: 'RJ'" in block
    # And it says out loud what the customer loses to the partition.
    assert any("45 cm short of the far wall" in note for note in config.notes)


def test_the_live_readout_is_the_shipped_entity_set(tmp_path):
    """§2.1, with its two corrections: there is no mmwave_distance and no
    mmwave_target_count. Reading either would be reading a sensor we do not
    ship."""
    site = SimulatedRadarSite("presence_bed1")
    try:
        entities = {entity["object_id"] for entity in site.device.entity_manifest()}
        assert "mmwave_distance" not in entities
        assert "mmwave_target_count" not in entities
        site.place("bed1", distance_cm=200.0, moving=True)
        site.advance(2.0)
        readout = site.readout()
        assert readout.presence is True
        assert readout.still_distance_cm or readout.moving_distance_cm
        assert "presence=ON" in readout.line()
    finally:
        site.close()


def test_a_room_with_no_partition_keeps_its_full_depth():
    site = SimulatedRadarSite("presence_living", house="default")
    try:
        config, _checks = run_mmwave(
            site,
            node="presence_living",
            far_wall_m=5.2,
            partition_m=None,
            positions_cm=[250.0],
            room_type="lighting",
            log=quiet,
        )
    finally:
        site.close()
    assert config.max_gate == gate_of(5.2) == 6
    assert config.max_distance_cm == 525.0
    assert config.absence_delay_s == 30.0
    assert config.notes == [] or all("short of the far wall" not in n for n in config.notes)


def test_an_unknown_node_is_refused_with_the_alternatives():
    with pytest.raises(CalibrationError) as excinfo:
        SimulatedRadarSite("presence_attic")
    assert "presence_bed1" in str(excinfo.value)


# =================================================================== the CLI


def test_the_constants_command_prints_and_refuses(capsys):
    assert main(["constants", "--shunt", "5.0", "--r1", "0.51", "--r2", "1950"]) == 0
    assert "17158.920" in capsys.readouterr().out
    assert main(["constants", "--shunt", "5.0", "--r1", "1950", "--r2", "0.51"]) == 2
    assert "REFUSED" in capsys.readouterr().out


def test_the_bench_command_writes_a_record_and_a_filter_block(tmp_path, capsys):
    code = main(
        [
            "bl0940",
            "--serial",
            "VYZ-DB-2026-000700",
            "--simulator",
            "--reference",
            "Yokogawa WT310E",
            "--reference-serial",
            "91K812345",
            "--reference-cal-due",
            "2026-09-30",
            "--operator",
            "TSK",
            "--records",
            str(tmp_path),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "result     PASS" in out
    assert "calibrate_linear" in out
    assert (tmp_path / "VYZ-DB-2026-000700.json").exists()
    assert main(["check-records", str(tmp_path)]) == 0


def test_check_records_fails_on_a_doctored_record(tmp_path, capsys):
    record = _doc_record()
    record["constants"]["gain_p"] = 1.0
    (tmp_path / "VYZ-DB-2026-000418.json").write_text(json.dumps(record))
    assert main(["check-records", str(tmp_path)]) == 1
    assert "gain_p" in capsys.readouterr().out


# ---------------------------------------------------------------- provenance


def test_a_record_says_whether_a_board_was_actually_measured(tmp_path):
    """§1.7 records are committed and an enclosure's QR code resolves to one.

    A file that cannot say whether it came off a bench or out of a model is a
    certificate for a board nobody metered, and `write_record` will then refuse
    the real calibration of that serial as a duplicate.
    """
    bench = SimulatedBench(noise={})
    try:
        record = run_bl0940(
            bench,
            serial="VYZ-DB-2026-000801",
            meter="a",
            shunt_mohm=5.0,
            r1_kohm=DATASHEET_R1_KOHM,
            r2_kohm=DATASHEET_R2_KOHM,
            operator="TSK",
            reference=REFERENCE,
            log=quiet,
        )
    finally:
        bench.close()
    assert record["bench"] == {"source": SimulatedBench.label, "simulated": True}
    # Provenance is not an arithmetic inconsistency, so the re-derivation
    # checker stays silent about it. `check-records` is what refuses it.
    assert check_record(record) == []


def test_a_simulator_record_is_a_rehearsal_in_a_scratch_directory(tmp_path, capsys):
    code = main(
        [
            "bl0940",
            "--serial",
            "VYZ-DB-2026-000802",
            "--simulator",
            "--reference",
            "Yokogawa WT310E",
            "--reference-serial",
            "91K812345",
            "--reference-cal-due",
            "2026-09-30",
            "--records",
            str(tmp_path),
        ]
    )
    assert code == 0
    assert "WARNING" not in capsys.readouterr().out
    assert main(["check-records", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "SIM " in out
    assert "not a calibration" in out


def test_a_simulator_record_in_the_committed_directory_is_refused(monkeypatch, tmp_path, capsys):
    """The one place it is a defect: the directory a QR code resolves into."""
    monkeypatch.setattr(calibrate, "RECORDS_DIR", tmp_path)
    code = main(
        [
            "bl0940",
            "--serial",
            "VYZ-DB-2026-000803",
            "--simulator",
            "--reference",
            "Yokogawa WT310E",
            "--reference-serial",
            "91K812345",
            "--reference-cal-due",
            "2026-09-30",
        ]
    )
    assert code == 0
    assert "WARNING" in capsys.readouterr().out
    assert main(["check-records"]) == 1
    assert "not a calibration" in capsys.readouterr().out


def test_the_mmwave_command_reports_not_exercised_distinctly(capsys):
    """Exit 3, not 0 and not 1: everything that could be exercised passed, and
    something could not be."""
    code = main(
        [
            "mmwave",
            "--node",
            "presence_bed1",
            "--far-wall",
            "4.2",
            "--partition",
            "4.2",
            "--bleed-room",
            "bed2",
            "--positions",
            "200,300",
            "--simulator",
            "--tuned-by",
            "RJ",
        ]
    )
    out = capsys.readouterr().out
    assert code == 3
    assert "not_exercised" in out
    assert "mmwave_max_distance_cm: 375" in out


def test_a_live_run_is_refused_rather_than_faked(capsys):
    assert main(["bl0940", "--serial", "X"]) == 2
    assert "only --simulator" in capsys.readouterr().err
    assert main(["mmwave", "--far-wall", "4.0"]) == 2
    assert "only --simulator" in capsys.readouterr().err


def test_the_live_readout_flag_actually_prints_frames(capsys):
    site = SimulatedRadarSite("presence_bed1")
    lines = []
    try:
        run_mmwave(
            site,
            node="presence_bed1",
            far_wall_m=4.2,
            partition_m=4.2,
            positions_cm=[200.0],
            bleed_room="bed2",
            log=lines.append,
            live=True,
        )
    finally:
        site.close()
    frames = [line for line in lines if "presence=" in line]
    assert len(frames) > 100
    assert any("presence=ON" in line for line in frames)
