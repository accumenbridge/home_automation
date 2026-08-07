"""Non-scan detection, tested for the errors that would end the product.

This suite is written around one asymmetry. A missed non-scan costs the shop
the price of a packet of rice. A *false* non-scan is an accusation of theft
against a named member of staff, delivered to their manager's phone, and it
cannot be withdrawn once it has been read. Everything here that looks
over-cautious is over-cautious on purpose, and every abstention has a test
proving the box abstains rather than guesses.

The fixture-driven precision and recall figures are in `test_accuracy.py`.
This file is the mechanism: pairing, pricing, clock skew, basket boundaries,
the clip, and the per-site tuning that decides all of it.

Run:
    PYTHONPATH=edge-vision python -m pytest edge-vision/tests/test_nonscan.py -q
"""

from __future__ import annotations

import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
EDGE_VISION = os.path.dirname(HERE)
for path in (EDGE_VISION, HERE):
    if path not in sys.path:
        sys.path.insert(0, path)

from pipeline.clips import MemoryClipWriter  # noqa: E402
from pipeline.events import MemorySink  # noqa: E402
from pipeline.geometry import Segment  # noqa: E402
from pipeline.pipeline import CameraPipeline  # noqa: E402
from pipeline.clock import ManualClock  # noqa: E402
from pipeline.rules import LineRule, RuleEngine, ZoneRule  # noqa: E402
from pipeline.rules.clipping import RetroClipper  # noqa: E402
from pipeline.rules.kinds import RetailEventKind  # noqa: E402
from pipeline.rules.nonscan import (  # noqa: E402
    ItemPass,
    NonScanCorrelator,
    PosBasket,
    PosLineItem,
    ScanLineRule,
    SkewEstimator,
    fnv1a64,
    incident_id,
    load_pos_baskets,
    pair_passes,
    parse_basket,
    price_unscanned,
)
from pipeline.rules.tuning import (  # noqa: E402
    MAX_USEFUL_WINDOW_S,
    MIN_SAFE_WINDOW_S,
    SCHEMA_VERSION,
    NonScanTuning,
    SiteTuning,
    TuningError,
    TuningStore,
    migrate_raw,
)
from pipeline.tracker import IoUTracker  # noqa: E402
from pipeline.types import BBox, Detection, Frame, PixelFormat  # noqa: E402

from fixtures.detector import BlobDetector  # noqa: E402

CAMERA = "till-1"
TILL = "till-1"
SITE = "fixture-site"
WALL = 1_786_000_000.0
#: The till line runs bottom-to-top so that "forward" is the +x side, which is
#: the direction items travel down the belt.
SCAN = Segment("scan", (160, 178), (160, 20))


# ==========================================================================
# Helpers
# ==========================================================================


def a_pass(
    at: float,
    *,
    track_id: int = 1,
    confidence: float = 0.9,
    after_gap: bool = False,
    pass_id: str = "",
) -> ItemPass:
    return ItemPass(
        pass_id=pass_id or f"p{track_id}-{at:.2f}",
        camera_id=CAMERA,
        till_id=TILL,
        track_id=track_id,
        ts=at,
        wall_ts=WALL + at,
        confidence=confidence,
        after_gap=after_gap,
    )


def a_line(at: float, rupees: float = 100.0, *, voided: bool = False, sku: str = "SKU"):
    return PosLineItem(
        sku=sku,
        description=sku,
        quantity=1,
        rupees=rupees,
        at=WALL + at,
        voided=voided,
    )


def a_basket(
    basket_id: str,
    opened: float,
    closed: float,
    lines,
    *,
    cashier: str = "c-ravi",
) -> PosBasket:
    return PosBasket(
        basket_id=basket_id,
        site_id=SITE,
        till_id=TILL,
        opened_at=WALL + opened,
        closed_at=WALL + closed,
        lines=tuple(lines),
        cashier_id=cashier,
        cashier_name="Ravi Menon",
    )


def a_correlator(
    tuning: NonScanTuning = None, *, synced: bool = True, **kwargs
) -> NonScanCorrelator:
    """A correlator for one till.

    ``synced=True`` asserts a measured, zero clock offset -- the state a till
    reaches after one clean basket, or after an installer verifies NTP. Without
    it every test here would be testing the calibration warm-up instead of the
    thing it is about; the warm-up has its own tests.
    """
    correlator = NonScanCorrelator(
        site_id=SITE,
        till_id=TILL,
        camera_id=CAMERA,
        tuning=tuning or NonScanTuning(),
        **kwargs,
    )
    if synced:
        correlator.skew.calibrate_to(0.0)
    return correlator


def frame(seq: int, data: bytes = b"", *, fps: float = 10.0, gap: bool = False) -> Frame:
    return Frame(
        camera_id=CAMERA,
        seq=seq,
        ts=seq / fps,
        width=320,
        height=180,
        pixel_format=PixelFormat.OPAQUE,
        data=data,
        gap_before=gap,
    )


def item_det(x: float, *, score: float = 0.95) -> Detection:
    """An item box whose foot is at (x, 100) -- what the scan line reads."""
    return Detection(label="item", score=score, box=BBox(x - 12, 80, x + 12, 100))


def run_rule(rule: ScanLineRule, xs, *, fps: float = 10.0, min_hits: int = 3):
    """Drive one rule with a sequence of foot x positions, one per frame."""
    tracker = IoUTracker(iou_threshold=0.2, min_hits=min_hits, max_age_s=1.0)
    for seq, x in enumerate(xs):
        dets = [] if x is None else [item_det(x)]
        update = tracker.update(CAMERA, dets, seq / fps)
        rule.evaluate(CAMERA, update, WALL + seq / fps)
    return rule.drain()


# ==========================================================================
# The package must export what the module it replaced exported
# ==========================================================================


def test_rules_package_still_exports_the_original_module() -> None:
    """`from pipeline.rules import ZoneRule` still means what it meant.

    `pipeline/rules.py` became `pipeline/rules/zones.py` when the retail rule
    set needed a package -- a package named `rules` takes precedence over a
    module named `rules.py` in the same directory. `pipeline/build.py` and
    `pipeline/pipeline.py` import these three names from `pipeline.rules` and
    always have; this asserts they are getting the same objects this module
    tests, out of one copy, rather than a second definition somewhere.
    """
    assert issubclass(ZoneRule, object) and issubclass(LineRule, object)
    engine = RuleEngine([])
    assert engine.labels() == []
    import pipeline.build as build

    assert build.ZoneRule is ZoneRule
    import pipeline.pipeline as pl

    assert pl.RuleEngine is RuleEngine

    import pipeline.rules.zones as zones
    from pipeline.rules.nonscan import Rule as NonScanBase

    assert zones.ZoneRule is ZoneRule
    # The retail rules subclass the *same* Rule. Two `Rule` classes would mean
    # `RuleEngine` silently skipping half the rule set.
    assert NonScanBase is zones.Rule
    assert issubclass(ScanLineRule, zones.Rule)

    # And the module it came from is gone, not shadowed and left behind.
    assert not os.path.exists(os.path.join(EDGE_VISION, "pipeline", "rules.py"))


# ==========================================================================
# ScanLineRule
# ==========================================================================


def test_one_item_crossing_produces_exactly_one_pass() -> None:
    rule = ScanLineRule("r", SCAN, till_id=TILL)
    passes = run_rule(rule, list(range(30, 250, 10)))
    assert len(passes) == 1
    assert passes[0].direction == "forward"
    assert passes[0].till_id == TILL
    assert 0.55 <= passes[0].confidence <= 1.0


def test_an_item_pulled_back_the_other_way_is_not_a_pass() -> None:
    """Direction is the whole point.

    A cashier drawing an item back towards themselves crosses the same line.
    Counting it would inflate the belt count against an unchanged POS count and
    report the honest basket as a non-scan.
    """
    rule = ScanLineRule("r", SCAN, till_id=TILL, direction="forward")
    passes = run_rule(rule, list(range(240, 20, -10)))
    assert passes == []
    assert rule.reverse_crossings == 1


def test_direction_any_is_refused() -> None:
    with pytest.raises(ValueError, match="forward"):
        ScanLineRule("r", SCAN, till_id=TILL, direction="any")


def test_a_rule_wide_cooldown_is_refused() -> None:
    """A cooldown here would silently under-count and report a clean till."""
    with pytest.raises(ValueError, match="cooldown"):
        ScanLineRule("r", SCAN, till_id=TILL, cooldown_s=5.0)


def test_a_wobbling_track_on_the_line_counts_once() -> None:
    """One item nudged back and forth across the line is one item."""
    rule = ScanLineRule("r", SCAN, till_id=TILL, lockout_s=0.8)
    xs = [130, 140, 150, 158, 165, 158, 165, 158, 165, 175, 190, 210]
    passes = run_rule(rule, xs)
    assert len(passes) == 1
    assert rule.lockout_suppressed >= 1


def test_four_items_in_four_seconds_are_four_passes() -> None:
    """The counter-test to the one above: the lockout must not eat real items."""
    rule = ScanLineRule("r", SCAN, till_id=TILL, lockout_s=0.8)
    tracker = IoUTracker(iou_threshold=0.2, min_hits=3, max_age_s=0.3)
    seq = 0
    for _ in range(4):
        for x in (110, 125, 140, 155, 170, 185, 200):
            update = tracker.update(CAMERA, [item_det(x)], seq / 10.0)
            rule.evaluate(CAMERA, update, WALL + seq / 10.0)
            seq += 1
        for _ in range(6):  # the belt is empty between items
            update = tracker.update(CAMERA, [], seq / 10.0)
            rule.evaluate(CAMERA, update, WALL + seq / 10.0)
            seq += 1
    assert len(rule.drain()) == 4


def test_a_track_that_never_crosses_the_segment_is_not_a_pass() -> None:
    """Something moving past the *end* of the line has not crossed the belt."""
    rule = ScanLineRule("r", SCAN, till_id=TILL)
    tracker = IoUTracker(iou_threshold=0.2, min_hits=3, max_age_s=1.0)
    for seq, x in enumerate([100, 130, 160, 190, 220]):
        # Foot at y=190, below the line's lower end at y=178.
        det = Detection(label="item", score=0.9, box=BBox(x - 12, 170, x + 12, 190))
        update = tracker.update(CAMERA, [det], seq / 10.0)
        rule.evaluate(CAMERA, update, WALL + seq / 10.0)
    assert rule.drain() == []


def test_a_pass_after_a_stream_gap_is_marked() -> None:
    rule = ScanLineRule("r", SCAN, till_id=TILL)
    tracker = IoUTracker(iou_threshold=0.2, min_hits=3, max_age_s=1.0)
    for seq, x in enumerate([100, 110, 120]):
        rule.evaluate(CAMERA, tracker.update(CAMERA, [item_det(x)], seq / 10.0), WALL)
    rule.note_gap()
    tracker.reset()
    for seq, x in enumerate([120, 130, 140, 150, 160, 170, 180], start=3):
        rule.evaluate(CAMERA, tracker.update(CAMERA, [item_det(x)], seq / 10.0), WALL)
    passes = rule.drain()
    assert len(passes) == 1
    assert passes[0].after_gap is True


def test_item_pass_events_never_ask_for_a_clip() -> None:
    """One clip per item is the whole shop's footage. The incident cuts later."""
    rule = ScanLineRule("r", SCAN, till_id=TILL)
    tracker = IoUTracker(iou_threshold=0.2, min_hits=3, max_age_s=1.0)
    events = []
    for seq, x in enumerate([110, 125, 140, 155, 170, 185, 200]):
        events += rule.evaluate(
            CAMERA, tracker.update(CAMERA, [item_det(x)], seq / 10.0), WALL
        )
    assert [e.kind for e in events] == [RetailEventKind.ITEM_PASS]
    assert events[0].detail["record_clip"] is False
    assert events[0].to_dict()["kind"] == "item_pass"


def test_the_rule_runs_inside_the_real_pipeline_on_real_pixels() -> None:
    """End to end through `CameraPipeline` with a detector that reads pixels."""
    from fixtures.render import background_for, render_frame, SceneObject

    obj = SceneObject(
        object_id="i1",
        label="item",
        enter_s=0.0,
        exit_s=2.6,
        size=(24, 20),
        start=(30, 100),
        end=(290, 100),
    )
    background = bytes(background_for(320, 180))
    rule = ScanLineRule("till-1.scan", SCAN, till_id=TILL)
    clock = ManualClock(start=0.0, wall_start=WALL)
    pipeline = CameraPipeline(
        CAMERA,
        detector=BlobDetector(labels=["item"]),
        rules=[rule],
        sink=MemorySink(),
        tracker=IoUTracker(iou_threshold=0.2, min_hits=3, max_age_s=1.0),
        clock=clock,
    )
    pipeline.start()
    for seq in range(26):
        t = seq / 10.0
        clock.advance(t - clock.monotonic())
        pipeline.process(
            Frame(
                camera_id=CAMERA,
                seq=seq,
                ts=t,
                width=320,
                height=180,
                pixel_format=PixelFormat.RGB24,
                data=render_frame(
                    width=320,
                    height=180,
                    background=background,
                    objects=[obj],
                    t=t,
                ),
            )
        )
    pipeline.stop()
    passes = rule.drain()
    assert len(passes) == 1
    # The geometric crossing is at t=1.3; detection lands on the first frame
    # where the foot is unambiguously past the line.
    assert 1.3 <= passes[0].ts <= 1.6


# ==========================================================================
# Pairing
# ==========================================================================


def test_one_scan_cannot_excuse_three_items() -> None:
    """The fraud this whole feature exists to catch.

    Three items swept past the scanner while one beep is rung. A "was there a
    scan near this pass" test says all three are fine; consuming each side once
    says two of them are not.
    """
    passes = [a_pass(10.0), a_pass(10.4, track_id=2), a_pass(10.8, track_id=3)]
    lines = [a_line(10.5)]
    pairs, unmatched = pair_passes(passes, lines, 3.0)
    assert len(pairs) == 1
    assert len(unmatched) == 2


def test_pairing_takes_the_closest_pair_first() -> None:
    passes = [a_pass(10.0), a_pass(12.0, track_id=2)]
    lines = [a_line(12.1), a_line(10.05)]
    pairs, unmatched = pair_passes(passes, lines, 3.0)
    assert unmatched == []
    assert sorted((p, l) for p, l, _ in pairs) == [(0, 1), (1, 0)]


def test_pairing_is_deterministic_under_ties() -> None:
    passes = [a_pass(10.0), a_pass(10.0, track_id=2)]
    lines = [a_line(10.0), a_line(10.0)]
    first = pair_passes(passes, lines, 3.0)
    second = pair_passes(list(reversed(passes))[::-1], lines, 3.0)
    assert first == second


def test_the_window_is_what_decides() -> None:
    passes = [a_pass(10.0)]
    lines = [a_line(12.5)]
    assert pair_passes(passes, lines, 3.0)[1] == []       # inside: matched
    assert pair_passes(passes, lines, 2.0)[1] == [0]      # outside: an accusation


def test_skew_is_applied_before_the_window_is_judged() -> None:
    passes = [a_pass(10.0)]
    lines = [a_line(14.0)]
    assert pair_passes(passes, lines, 3.0)[1] == [0]
    assert pair_passes(passes, lines, 3.0, skew_s=4.0)[1] == []


# ==========================================================================
# Pricing
# ==========================================================================


def test_an_unpriceable_incident_is_not_a_zero_rupee_incident() -> None:
    """Rule 3 from docs/architecture.md, applied to money.

    A shop owner who catches the system reporting a zero-rupee theft stops
    believing the eight-thousand-rupee one on the next row.
    """
    rupees, basis = price_unscanned(2, [], site_median_rupees=None)
    assert rupees is None
    assert basis == "unpriced"


def test_basket_mean_is_preferred_over_the_site_median() -> None:
    lines = [a_line(1.0, 100.0), a_line(2.0, 300.0)]
    rupees, basis = price_unscanned(1, lines, site_median_rupees=50.0)
    assert (rupees, basis) == (200.0, "basket_mean")


def test_the_site_median_is_the_fallback_and_says_so() -> None:
    rupees, basis = price_unscanned(3, [], site_median_rupees=84.5)
    assert (rupees, basis) == (253.5, "site_median")


def test_a_voided_line_prices_the_item_exactly() -> None:
    """Scanned, bagged, then taken off the bill. The till knows the price."""
    voided = [a_line(5.0, 249.0, voided=True)]
    rupees, basis = price_unscanned(1, [], voided_matched=voided, site_median_rupees=9.0)
    assert (rupees, basis) == (249.0, "pos_exact")


def test_a_zero_site_median_is_refused_as_a_basis() -> None:
    with pytest.raises(TuningError, match="not 'unknown'"):
        NonScanTuning(site_median_rupees=0.0).validate()


# ==========================================================================
# Clock skew
# ==========================================================================


def test_calibration_finds_a_four_second_offset_from_the_raw_streams() -> None:
    """No basket membership is involved, which is the point.

    Membership is what the offset is needed to compute. Estimating the offset
    *from* membership is circular, and the circle closes on a confident wrong
    answer -- which is exactly what the `till_lane_clock_skew` fixture did
    before this was written.
    """
    est = SkewEstimator()
    passes = [1.0, 2.6, 4.2, 9.0, 10.6, 20.0, 21.7]
    lines = [p + 4.05 for p in passes]
    assert est.calibrate(passes, lines) is True
    assert est.calibrated is True
    assert abs(est.skew_s - 4.05) < 0.05


def test_calibration_refuses_an_ambiguous_alignment() -> None:
    """Perfectly periodic items align just as well one item out.

    Refusing here is the difference between correcting a clock and inventing a
    correction; the invented one accuses every basket in the shop.
    """
    est = SkewEstimator()
    # Five evenly spaced passes against three evenly spaced lines: -1 s, 0 s
    # and +1 s all align exactly three events, so there is no winner. This is
    # the shape a till with several non-scans in a row actually produces, and
    # refusing is the safe direction -- the basket comes back unjudged.
    passes = [0.0, 1.0, 2.0, 3.0, 4.0]
    lines = [1.0, 2.0, 3.0]
    assert est.calibrate(passes, lines) is False
    assert est.calibrated is False


def test_calibration_needs_something_to_work_with() -> None:
    est = SkewEstimator()
    assert est.calibrate([1.0], [1.0]) is False


def test_only_baskets_whose_counts_agree_teach_the_offset() -> None:
    """A genuine non-scan must never drag the correction towards excusing itself."""
    est = SkewEstimator()
    est.observe([a_pass(1.0), a_pass(2.0, track_id=2), a_pass(3.0, track_id=3)],
                [a_line(1.5), a_line(2.5)])
    assert est.samples == []
    est.observe([a_pass(1.0), a_pass(2.0, track_id=2)], [a_line(1.4), a_line(2.4)])
    assert len(est.samples) == 1
    assert abs(est.skew_s - 0.4) < 1e-4


def test_the_offset_is_a_median_not_a_mean() -> None:
    est = SkewEstimator()
    for delta in (0.4, 0.4, 0.4, 30.0):
        est.observe(
            [a_pass(1.0), a_pass(2.0, track_id=2)],
            [a_line(1.0 + delta), a_line(2.0 + delta)],
        )
    assert abs(est.skew_s - 0.4) < 1e-4


def test_clocks_too_far_apart_are_reported_as_uncorrelatable() -> None:
    est = SkewEstimator(max_skew_s=5.0)
    est.observe([a_pass(1.0), a_pass(2.0, track_id=2)],
                [a_line(9.0), a_line(10.0)])
    assert est.reliable is False


# ==========================================================================
# The correlator
# ==========================================================================


def _feed(correlator, passes, baskets):
    for item in passes:
        correlator.observe_pass(item)
    out = []
    for basket in baskets:
        out.extend(correlator.ingest_basket(basket))
    out.extend(correlator.flush())
    return out


def test_a_clean_till_produces_nothing() -> None:
    correlator = a_correlator()
    passes = [a_pass(1.0), a_pass(3.0, track_id=2), a_pass(5.0, track_id=3)]
    baskets = [a_basket("b1", 0.0, 6.0, [a_line(1.1), a_line(3.1), a_line(5.1)])]
    outcomes = _feed(correlator, passes, baskets)
    assert [o.basket_id for o in outcomes] == ["b1"]
    assert outcomes[0].clean
    assert outcomes[0].matched_pairs == 3


def test_an_unmatched_pass_becomes_an_incident() -> None:
    correlator = a_correlator(NonScanTuning(advisory_only=False))
    passes = [a_pass(1.0), a_pass(3.0, track_id=2), a_pass(5.0, track_id=3)]
    baskets = [a_basket("b1", 0.0, 6.0, [a_line(1.1, 120.0), a_line(3.1, 80.0)])]
    outcomes = _feed(correlator, passes, baskets)
    incident = outcomes[0].incident
    assert incident is not None
    assert incident.unscanned_count == 1
    assert incident.items_seen == 3
    assert incident.items_scanned == 2
    assert incident.rupees == 100.0
    assert incident.rupee_basis == "basket_mean"


def test_the_tail_never_reaches_into_the_next_customers_basket() -> None:
    """The bug that gives one basket three customers' shopping.

    `basket_tail_s` is fifteen seconds because bagging continues after the last
    beep. At a busy counter the gap between baskets is two. Without the
    one-basket lookahead that clips the tail, the first basket is credited with
    everything that followed and reported as a shoplifting, and every number in
    the report is internally consistent.
    """
    tuning = NonScanTuning(advisory_only=False, basket_tail_s=15.0)
    correlator = a_correlator(tuning)
    passes = [
        a_pass(1.0), a_pass(3.0, track_id=2),          # basket 1
        a_pass(11.0, track_id=3), a_pass(13.0, track_id=4),  # basket 2
        a_pass(21.0, track_id=5),                       # basket 3
    ]
    baskets = [
        a_basket("b1", 0.0, 5.0, [a_line(1.1), a_line(3.1)]),
        a_basket("b2", 10.0, 15.0, [a_line(11.1), a_line(13.1)]),
        a_basket("b3", 20.0, 25.0, [a_line(21.1)]),
    ]
    outcomes = _feed(correlator, passes, baskets)
    assert [o.basket_id for o in outcomes] == ["b1", "b2", "b3"]
    assert [o.passes_considered for o in outcomes] == [2, 2, 1]
    assert all(o.clean for o in outcomes)


def test_a_basket_is_held_until_the_next_one_is_known() -> None:
    correlator = a_correlator()
    correlator.observe_pass(a_pass(1.0))
    correlator.observe_pass(a_pass(2.0, track_id=2))
    correlator.observe_pass(a_pass(3.0, track_id=3))
    assert correlator.ingest_basket(
        a_basket("b1", 0.0, 5.0, [a_line(1.1), a_line(2.1), a_line(3.1)])
    ) == []
    settled = correlator.flush()
    assert [o.basket_id for o in settled] == ["b1"]


def test_nothing_is_judged_until_the_clock_has_been_measured() -> None:
    """Correlating against a clock nobody has measured is guessing.

    With no way to calibrate -- one basket, too few events -- the correlator
    reports the basket as unjudged rather than producing the incident the
    arithmetic would happily produce.
    """
    correlator = a_correlator(NonScanTuning(advisory_only=False), synced=False)
    passes = [a_pass(1.0), a_pass(3.0, track_id=2)]
    baskets = [a_basket("b1", 0.0, 6.0, [a_line(1.1)])]
    outcomes = _feed(correlator, passes, baskets)
    assert outcomes[0].incident is None
    assert outcomes[0].unjudged == "skew_unmeasured"
    assert "clock" in outcomes[0].unjudged_reason


def test_a_four_second_till_clock_does_not_accuse_anybody() -> None:
    """The whole point of calibration, end to end through the correlator."""
    offset = 4.0
    tuning = NonScanTuning(advisory_only=False, correlation_window_s=3.0)
    correlator = a_correlator(tuning, synced=False)
    passes, baskets = [], []
    track = 0
    for index, opened in enumerate((0.0, 10.0, 20.0, 30.0)):
        lines = []
        for k in range(3):
            track += 1
            at = opened + 1.0 + 2.0 * k
            passes.append(a_pass(at, track_id=track))
            lines.append(a_line(at + 0.1 + offset, 90.0, sku=f"S{track}"))
        baskets.append(a_basket(f"b{index}", opened, opened + 7.0, lines))
    outcomes = _feed(correlator, passes, baskets)
    assert [o.incident for o in outcomes] == [None] * 4
    assert abs(outcomes[-1].skew_applied_s - 4.1) < 0.2


def test_without_skew_correction_the_same_till_accuses_every_basket() -> None:
    """The control case. This is what the mechanism is protecting against."""
    offset = 4.0
    tuning = NonScanTuning(advisory_only=False, skew_correction=False)
    correlator = a_correlator(tuning)
    passes, baskets = [], []
    track = 0
    for index, opened in enumerate((0.0, 10.0, 20.0, 30.0)):
        lines = []
        for k in range(3):
            track += 1
            at = opened + 1.0 + 2.0 * k
            passes.append(a_pass(at, track_id=track))
            lines.append(a_line(at + 0.1 + offset, 90.0, sku=f"S{track}"))
        baskets.append(a_basket(f"b{index}", opened, opened + 7.0, lines))
    outcomes = _feed(correlator, passes, baskets)
    accused = [o for o in outcomes if o.incident is not None]
    assert len(accused) == 4, "every basket at this till is reported, all falsely"


def test_a_stream_gap_makes_the_basket_unjudged() -> None:
    """A gap splits one track in two: one item, two passes, one accusation."""
    correlator = a_correlator(NonScanTuning(advisory_only=False))
    for item in (a_pass(1.0), a_pass(3.0, track_id=2), a_pass(5.0, track_id=3)):
        correlator.observe_pass(item)
    correlator.note_stream_gap(WALL + 2.5)
    outcomes = _feed(correlator, [], [a_basket("b1", 0.0, 6.0, [a_line(1.1)])])
    assert outcomes[0].unjudged == "stream_gap"
    assert outcomes[0].incident is None


def test_a_till_with_no_scannable_lines_is_unjudged_not_accused() -> None:
    correlator = a_correlator(NonScanTuning(advisory_only=False))
    passes = [a_pass(1.0), a_pass(3.0, track_id=2)]
    baskets = [a_basket("b1", 0.0, 6.0, [a_line(1.1, voided=True)])]
    outcomes = _feed(correlator, passes, baskets)
    assert outcomes[0].unjudged == "no_pos_lines"


def test_passes_no_basket_ever_claimed_are_reported_as_a_broken_export() -> None:
    """A till whose export stopped at lunchtime must not look like theft."""
    correlator = a_correlator()
    for index in range(4):
        correlator.observe_pass(a_pass(float(index), track_id=index + 1))
    outcomes = correlator.sweep(WALL + 3600.0)
    assert len(outcomes) == 1
    assert outcomes[0].unjudged == "orphan_passes"
    assert outcomes[0].passes_considered == 4


def test_a_sweep_never_retires_evidence_a_queued_basket_still_needs() -> None:
    correlator = a_correlator()
    for index in range(3):
        correlator.observe_pass(a_pass(float(index) + 1.0, track_id=index + 1))
    correlator.ingest_basket(a_basket("b1", 0.0, 6.0, [a_line(1.1)]))
    assert correlator.sweep(WALL + 3600.0) == []
    assert correlator.buffered_passes == 3


def test_a_low_confidence_pass_is_dropped_and_counted() -> None:
    """An item the camera could not see properly must not become evidence."""
    tuning = NonScanTuning(advisory_only=False, min_confidence=0.55)
    correlator = a_correlator(tuning)
    passes = [a_pass(1.0), a_pass(3.0, track_id=2, confidence=0.42)]
    baskets = [a_basket("b1", 0.0, 6.0, [a_line(1.1)])]
    outcomes = _feed(correlator, passes, baskets)
    assert outcomes[0].incident is None
    assert outcomes[0].passes_dropped_low_confidence == 1


def test_tolerance_suppresses_a_single_unmatched_pass_when_a_site_asks_for_it() -> None:
    tuning = NonScanTuning(advisory_only=False, tolerance_items=1)
    correlator = a_correlator(tuning)
    passes = [a_pass(1.0), a_pass(3.0, track_id=2)]
    baskets = [a_basket("b1", 0.0, 6.0, [a_line(1.1)])]
    assert _feed(correlator, passes, baskets)[0].incident is None


def test_an_advisory_site_never_names_a_cashier() -> None:
    """The default for a new site: a feed to tune against, and no accusations."""
    correlator = a_correlator(NonScanTuning(advisory_only=True))
    passes = [a_pass(1.0), a_pass(3.0, track_id=2)]
    baskets = [a_basket("b1", 0.0, 6.0, [a_line(1.1, 120.0)])]
    incident = _feed(correlator, passes, baskets)[0].incident
    assert incident is not None
    assert incident.advisory is True
    assert incident.cashier_id is None
    assert incident.cashier_name is None
    assert any("advisory" in note for note in incident.notes)


def test_a_tuned_site_does_name_the_cashier() -> None:
    tuning = NonScanTuning(advisory_only=False, attribute_to_cashier=True)
    correlator = a_correlator(tuning)
    passes = [a_pass(1.0), a_pass(3.0, track_id=2)]
    baskets = [a_basket("b1", 0.0, 6.0, [a_line(1.1, 120.0)])]
    incident = _feed(correlator, passes, baskets)[0].incident
    assert incident.cashier_id == "c-ravi"
    assert incident.cashier_name == "Ravi Menon"
    assert incident.advisory is False


def test_an_incident_records_the_tuning_that_produced_it() -> None:
    """A disputed report has to be replayable against the settings of the day."""
    correlator = a_correlator(
        NonScanTuning(advisory_only=False),
        tuning_revision=7,
        tuning_fingerprint="deadbeefcafe0001",
    )
    incident = _feed(
        correlator,
        [a_pass(1.0), a_pass(3.0, track_id=2)],
        [a_basket("b1", 0.0, 6.0, [a_line(1.1)])],
    )[0].incident
    assert incident.tuning_revision == 7
    assert incident.tuning_fingerprint == "deadbeefcafe0001"
    assert incident.to_dict()["tuningRevision"] == 7


def test_the_till_id_of_a_pass_is_checked() -> None:
    correlator = a_correlator()
    stray = ItemPass(
        pass_id="x", camera_id=CAMERA, till_id="till-9", track_id=1,
        ts=1.0, wall_ts=WALL + 1.0, confidence=0.9,
    )
    with pytest.raises(ValueError, match="till"):
        correlator.observe_pass(stray)


# ==========================================================================
# Identity: the same basket judged twice must be one row, not two
# ==========================================================================


def test_fnv1a64_matches_the_published_vectors() -> None:
    """The app derives incident ids with the same function, in TypeScript.

    An id that differed between the box and the phone would show a shop owner
    the same basket twice, described as two separate thefts.
    """
    assert fnv1a64("") == "cbf29ce484222325"
    assert fnv1a64("a") == "af63dc4c8601ec8c"
    assert fnv1a64("foobar") == "85944171f73967e8"


def test_incident_ids_are_stable_and_order_independent() -> None:
    assert incident_id("b1", ["p2", "p1"]) == incident_id("b1", ["p1", "p2"])
    assert incident_id("b1", ["p1"]) != incident_id("b2", ["p1"])


def test_incident_id_matches_the_app_derivation() -> None:
    """`ns_` + fnv1a64("<basket>|<sorted,pass,ids>") -- see correlate.ts."""
    expected = "ns_" + fnv1a64("b1|p1,p2")
    assert incident_id("b1", ["p2", "p1"]) == expected


def test_re_correlating_the_same_basket_gives_the_same_incident_id() -> None:
    def judge():
        correlator = a_correlator(NonScanTuning(advisory_only=False))
        return _feed(
            correlator,
            [a_pass(1.0), a_pass(3.0, track_id=2)],
            [a_basket("b1", 0.0, 6.0, [a_line(1.1)])],
        )[0].incident
    assert judge().incident_id == judge().incident_id


# ==========================================================================
# The clip
# ==========================================================================


def _clipper(**kwargs) -> RetroClipper:
    return RetroClipper(MemoryClipWriter(), **kwargs)


def test_the_clip_is_cut_out_of_the_past_and_is_five_seconds() -> None:
    clipper = _clipper(buffer_s=90.0, max_frames=2000)
    for seq in range(400):
        clipper.observe(frame(seq))
    clip = clipper.cut("c1", CAMERA, 10.0, 15.0)
    assert clip is not None
    assert clip.truncated is False
    assert abs(clip.duration - 5.0) < 0.15
    assert clip.frames == 51


def test_a_short_clip_says_it_is_short() -> None:
    """A clip labelled five seconds that holds one is worse than no clip.

    The manager watches it, sees nothing, and concludes the system is wrong
    rather than that the buffer was.
    """
    clipper = _clipper(buffer_s=2.0, max_frames=2000)
    for seq in range(200):
        clipper.observe(frame(seq))
    clip = clipper.cut("c1", CAMERA, 14.0, 19.0)
    assert clip is not None
    assert clip.truncated is True
    assert clip.duration < 5.0
    assert clip.to_detail()["clip_truncated"] is True


def test_a_window_that_has_been_evicted_returns_nothing_and_is_counted() -> None:
    clipper = _clipper(buffer_s=2.0, max_frames=2000)
    for seq in range(200):
        clipper.observe(frame(seq))
    assert clipper.cut("c1", CAMERA, 1.0, 3.0) is None
    assert clipper.cuts_missed == 1


def test_an_incident_carries_its_clip() -> None:
    clipper = _clipper(buffer_s=90.0, max_frames=2000)
    for seq in range(200):
        clipper.observe(frame(seq))
    correlator = a_correlator(NonScanTuning(advisory_only=False), clipper=clipper)
    incident = _feed(
        correlator,
        [a_pass(6.0), a_pass(8.0, track_id=2)],
        [a_basket("b1", 5.0, 12.0, [a_line(6.1)])],
    )[0].incident
    assert incident.clip is not None
    assert abs(incident.clip.duration - 5.0) < 0.15
    assert incident.to_dict()["clipSeconds"] == pytest.approx(5.0, abs=0.15)
    assert incident.to_event().clip_id == incident.clip.clip_id


def test_an_incident_with_no_buffer_says_it_has_no_footage() -> None:
    correlator = a_correlator(NonScanTuning(advisory_only=False), clipper=None)
    incident = _feed(
        correlator,
        [a_pass(1.0), a_pass(3.0, track_id=2)],
        [a_basket("b1", 0.0, 6.0, [a_line(1.1)])],
    )[0].incident
    assert incident.clip is None
    assert any("no clip" in note for note in incident.notes)
    assert incident.to_dict()["clipId"] is None


def test_an_incident_whose_footage_was_evicted_says_so() -> None:
    clipper = _clipper(buffer_s=1.0, max_frames=2000)
    for seq in range(300):
        clipper.observe(frame(seq))
    correlator = a_correlator(NonScanTuning(advisory_only=False), clipper=clipper)
    incident = _feed(
        correlator,
        [a_pass(1.0), a_pass(3.0, track_id=2)],
        [a_basket("b1", 0.0, 6.0, [a_line(1.1)])],
    )[0].incident
    assert incident.clip is None
    assert any("evicted" in note for note in incident.notes)


def test_no_event_this_module_produces_carries_pixels() -> None:
    """Frames never leave the box. Same promise as pipeline/events.py."""
    clipper = _clipper(buffer_s=90.0, max_frames=2000)
    for seq in range(200):
        clipper.observe(frame(seq, data=b"\x01\x02\x03" * 100))
    correlator = a_correlator(NonScanTuning(advisory_only=False), clipper=clipper)
    incident = _feed(
        correlator,
        [a_pass(6.0), a_pass(8.0, track_id=2)],
        [a_basket("b1", 5.0, 12.0, [a_line(6.1)])],
    )[0].incident
    payload = json.loads(incident.to_event().to_json())

    def walk(node):
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
        else:
            assert not isinstance(node, (bytes, bytearray)), node

    walk(payload)
    assert "clip_path" in json.dumps(payload) or payload.get("clip_path") is None


# ==========================================================================
# POS ingestion
# ==========================================================================


def test_a_basket_arrives_in_milliseconds_and_is_held_in_seconds() -> None:
    basket = parse_basket(
        {
            "id": "b1", "siteId": SITE, "tillId": TILL,
            "openedAt": 1_786_000_000_000, "closedAt": 1_786_000_007_000,
            "cashierId": "c1", "cashierName": "A",
            "lines": [
                {"sku": "X", "description": "X", "quantity": 1,
                 "rupees": 40.0, "at": 1_786_000_002_500},
                {"sku": "Y", "description": "Y", "quantity": 1,
                 "rupees": 60.0, "at": 1_786_000_004_000, "voided": True},
            ],
        }
    )
    assert basket.opened_at == 1_786_000_000.0
    assert basket.lines[0].at == 1_786_000_002.5
    assert len(basket.scannable) == 1
    assert len(basket.voided) == 1


def test_a_basket_that_closed_before_it_opened_is_refused() -> None:
    with pytest.raises(ValueError, match="closed before"):
        a_basket("b1", 10.0, 5.0, [])


def test_a_jsonl_export_loads_in_order(tmp_path) -> None:
    path = tmp_path / "pos.jsonl"
    rows = [
        {"id": "b2", "siteId": SITE, "tillId": TILL, "openedAt": 20000,
         "closedAt": 25000, "lines": []},
        {"id": "b1", "siteId": SITE, "tillId": TILL, "openedAt": 10000,
         "closedAt": 15000, "lines": []},
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n\n")
    baskets = load_pos_baskets(str(path))
    assert [b.basket_id for b in baskets] == ["b1", "b2"]


def test_a_broken_export_line_names_the_line(tmp_path) -> None:
    path = tmp_path / "pos.jsonl"
    path.write_text('{"id": "b1"}\n')
    with pytest.raises(ValueError, match=r"pos\.jsonl:1"):
        load_pos_baskets(str(path))


# ==========================================================================
# Tuning: the parameter that decides the false-positive rate
# ==========================================================================


def test_a_window_below_the_floor_is_refused_with_the_reason() -> None:
    with pytest.raises(TuningError) as exc:
        NonScanTuning(correlation_window_s=MIN_SAFE_WINDOW_S - 0.1).validate()
    message = str(exc.value)
    assert "drift" in message and "cashier" in message


def test_a_window_above_the_ceiling_is_refused_with_the_reason() -> None:
    with pytest.raises(TuningError) as exc:
        NonScanTuning(correlation_window_s=MAX_USEFUL_WINDOW_S + 1).validate()
    assert "sweethearting" in str(exc.value)


def test_advisory_and_attribution_together_are_refused() -> None:
    with pytest.raises(TuningError, match="advisory"):
        NonScanTuning(advisory_only=True, attribute_to_cashier=True).validate()


def test_a_clip_buffer_too_short_for_the_tail_is_refused() -> None:
    """Otherwise every incident arrives without footage, and nobody acts."""
    with pytest.raises(TuningError, match="evicted"):
        NonScanTuning(basket_tail_s=30.0, clip_buffer_s=20.0).validate()


def test_a_zero_length_clip_is_refused() -> None:
    with pytest.raises(TuningError, match="assertion"):
        NonScanTuning(clip_pre_s=0.0, clip_post_s=0.0).validate()


def test_the_default_tuning_is_the_cautious_one() -> None:
    """What a site gets if nobody tunes it: a feed, and no accusations."""
    tuning = NonScanTuning()
    assert tuning.advisory_only is True
    assert tuning.attribute_to_cashier is False
    assert tuning.correlation_window_s == 3.0
    assert tuning.tolerance_items == 0
    assert tuning.clip_seconds == 5.0


# ==========================================================================
# Tuning: versioning that bites
# ==========================================================================


def _site(**overrides) -> SiteTuning:
    return SiteTuning(site_id="kochi", revision=3, **overrides)


def test_the_fingerprint_covers_behaviour_and_not_the_note() -> None:
    a = _site(note="first")
    b = _site(note="second", updated_by="someone")
    assert a.fingerprint == b.fingerprint
    c = _site(non_scan=NonScanTuning(correlation_window_s=4.0))
    assert c.fingerprint != a.fingerprint


def test_a_file_edited_without_re_stamping_is_refused() -> None:
    """The whole point of the fingerprint.

    Incidents already filed against revision 3 were produced by settings that
    are no longer in the file, and there is no way to defend them.
    """
    payload = _site().to_dict()
    payload["non_scan"]["correlation_window_s"] = 6.0
    with pytest.raises(TuningError) as exc:
        SiteTuning.from_dict(payload)
    assert "without re-stamping" in str(exc.value)


def test_stamping_bumps_the_revision_and_demands_a_reason() -> None:
    site = _site()
    with pytest.raises(TuningError, match="needs a note"):
        site.stamped(updated_by="ops", note="   ", updated_at="2026-08-07")
    with pytest.raises(TuningError, match="needs an author"):
        site.stamped(updated_by="", note="widened window", updated_at="2026-08-07")
    stamped = site.stamped(
        updated_by="ops@veyviz.in",
        note="window 3.0 -> 4.0 while till 3's NTP is fixed",
        updated_at="2026-08-07T11:20:00+05:30",
    )
    assert stamped.revision == 4
    assert stamped.fingerprint == site.fingerprint  # behaviour unchanged
    assert SiteTuning.from_dict(stamped.to_dict()).revision == 4


def test_an_unknown_key_is_an_error_not_a_setting_nobody_applied() -> None:
    with pytest.raises(TuningError, match="unknown key"):
        NonScanTuning.from_dict({"corelation_window_s": 3.0})


def test_a_v1_file_migrates_and_returns_to_advisory() -> None:
    """v1 had no advisory concept: every site named a cashier from hour one."""
    legacy = {
        "schema_version": 1,
        "sites": [
            {
                "site_id": "old-site",
                "revision": 4,
                "note": "live since March",
                "fingerprint": "stale00000000000",
                "non_scan": {"match_window_ms": 2500, "basket_tail_ms": 12000},
            }
        ],
    }
    store = TuningStore.from_dict(legacy, source="legacy.yaml")
    site = store.get("old-site")
    assert site.non_scan.correlation_window_s == 2.5
    assert site.non_scan.basket_tail_s == 12.0
    assert site.non_scan.advisory_only is True
    assert site.non_scan.attribute_to_cashier is False
    assert "migrated from tuning schema v1" in site.note


def test_a_file_from_a_newer_build_is_refused() -> None:
    with pytest.raises(TuningError, match="newer file on an older"):
        migrate_raw({"schema_version": SCHEMA_VERSION + 1, "sites": []})


def test_a_site_with_no_tuning_is_not_a_site_running_on_defaults() -> None:
    store = TuningStore([_site()])
    with pytest.raises(TuningError) as exc:
        store.get("thrissur")
    assert "nobody commissioned" in str(exc.value)


def test_the_shipped_example_file_loads_and_lists_its_advisory_sites() -> None:
    path = os.path.join(EDGE_VISION, "pipeline", "rules", "tuning.example.yaml")
    store = TuningStore.load(path)
    assert store.site_ids == ["kochi-mg-road", "thrissur-round"]
    assert store.advisory_sites() == ["kochi-mg-road"]
    tuned = store.get("thrissur-round")
    assert tuned.non_scan.attribute_to_cashier is True
    assert tuned.note.strip(), "a site that names people needs a written reason"


def test_the_example_file_round_trips(tmp_path) -> None:
    path = os.path.join(EDGE_VISION, "pipeline", "rules", "tuning.example.yaml")
    store = TuningStore.load(path)
    out = tmp_path / "copy.yaml"
    store.dump(str(out))
    again = TuningStore.load(str(out))
    assert again.get("kochi-mg-road").fingerprint == store.get(
        "kochi-mg-road"
    ).fingerprint
