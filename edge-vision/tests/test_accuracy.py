"""Precision and recall against labelled fixtures -- and what that is worth.

READ THIS BEFORE QUOTING A NUMBER FROM THIS FILE
------------------------------------------------
Every figure below is measured against **synthetic** video. The frames are
coloured rectangles drawn by `tests/fixtures/render.py` and found again by a
colour search in `tests/fixtures/detector.py`. There is no model, no camera,
no shop and no person anywhere in this suite.

What the numbers do measure, honestly:

* the tracker, the confirmation threshold, the scan-line geometry, the
  basket-boundary arithmetic, the clock-skew calibration, the pricing and the
  correlator's refusals, all running end to end on detections that arrive with
  occlusion, dropout, stream gaps and spurious blobs in them;
* against ground truth written by hand into the scene JSON before the pipeline
  was run over it, not recorded from what the pipeline said.

What they do not measure, at all:

* whether a real detector finds an item on a real belt;
* what a real shop's lighting, motion blur, hands, trolleys, reflections and
  jostling do to any of it;
* any false-positive rate that could be quoted to a customer.

`docs/phase-6-review.md` lists exactly what has to be re-measured on recorded
store footage before this feature is sold to anybody. A precision figure from
this file presented as a benchmark would be worse than shipping no benchmark at
all, because it would end the conversation that has to happen instead.

Run:
    PYTHONPATH=edge-vision python -m pytest edge-vision/tests/test_accuracy.py -q
"""

from __future__ import annotations

import functools
import os
import sys
from dataclasses import dataclass
from typing import Dict, List, Tuple

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
EDGE_VISION = os.path.dirname(HERE)
for path in (EDGE_VISION, HERE):
    if path not in sys.path:
        sys.path.insert(0, path)

from pipeline.rules.kinds import RetailEventKind as Kind  # noqa: E402
from pipeline.rules.retail import (  # noqa: E402
    AfterHoursRule,
    AttendanceRule,
    FootfallRule,
    IdentityMatch,
    NullIdentityMatcher,
    PpeRule,
    QueueRule,
    ShelfGapRule,
    local_minutes,
)
from pipeline.rules.tuning import (  # noqa: E402
    AfterHoursTuning,
    AttendanceTuning,
    FootfallTuning,
    NonScanTuning,
    PpeTuning,
    QueueTuning,
    ShelfTuning,
)

from fixtures.identity import ScriptedIdentityMatcher  # noqa: E402
from fixtures.scenes import (  # noqa: E402
    Scene,
    load_scene,
    run_rule_scene,
    run_till_scene,
    scene_names,
)

# ==========================================================================
# Determinism
# ==========================================================================

#: SHA-256 over every rendered byte of each scene. Pinned so that a change to
#: the renderer cannot quietly move a precision figure: the fixtures have to
#: fail first, and somebody has to decide the new frames are the intended ones.
STREAM_DIGESTS: Dict[str, str] = {
    "after_hours": "8fee7aa80ae347a0ee57b7901e095fff",
    "shelf_aisle": "6a83bb6f7abb492d6983d6b4efe2c6f5",
    "store_floor": "1f4042a276845222ff68b7338b61c185",
    "till_lane_clean": "5d96653f041648a16b7f4503327ff759",
    "till_lane_clock_skew": "dd782f3c2aebbf6f1ef55995c666829e",
    "till_lane_nonscan": "7113d0ce23befe087691a9207ffc5c74",
    "till_lane_stream_gap": "d92f1c57fedc2aa6e60d9475869c496d",
}

TILL_SCENES = (
    "till_lane_clean",
    "till_lane_nonscan",
    "till_lane_clock_skew",
    "till_lane_stream_gap",
)

#: What a site looks like once it has been tuned and signed off: incidents are
#: findings and they carry a name. The accuracy of *that* state is what matters,
#: so it is what these fixtures are scored in.
LIVE_TUNING = NonScanTuning(advisory_only=False, attribute_to_cashier=True)


@dataclass(frozen=True)
class Score:
    """Counts first, ratios derived. A ratio with no counts under it hides n=3."""

    true_positives: int = 0
    false_positives: int = 0
    false_negatives: int = 0

    def __add__(self, other: "Score") -> "Score":
        return Score(
            self.true_positives + other.true_positives,
            self.false_positives + other.false_positives,
            self.false_negatives + other.false_negatives,
        )

    @property
    def precision(self) -> float:
        found = self.true_positives + self.false_positives
        # No reports at all is precision 1.0 here, deliberately: a run that
        # accused nobody accused nobody wrongly. Recall is what catches a
        # system that has quietly stopped working.
        return 1.0 if found == 0 else self.true_positives / found
    @property
    def recall(self) -> float:
        real = self.true_positives + self.false_negatives
        return 1.0 if real == 0 else self.true_positives / real

    def __str__(self) -> str:
        return (
            f"tp={self.true_positives} fp={self.false_positives} "
            f"fn={self.false_negatives} "
            f"precision={self.precision:.3f} recall={self.recall:.3f}"
        )


@functools.lru_cache(maxsize=None)
def till_run(name: str, skew_correction: bool = True):
    scene = load_scene(name)
    tuning = (
        LIVE_TUNING
        if skew_correction
        else NonScanTuning(
            advisory_only=False, attribute_to_cashier=True, skew_correction=False
        )
    )
    return scene, run_till_scene(scene, tuning)


def score_till(scene: Scene, run) -> Tuple[Score, List[str], List[str]]:
    """Score one till scene at the level a manager reviews: per basket.

    A basket is a true positive when ground truth says it contains at least one
    unscanned item and the box reported it; a false positive when the box
    reported a basket ground truth says is clean. A basket the box declined to
    judge is neither -- it produced no accusation and made no claim, and
    counting an abstention as a miss would push the design towards guessing.
    """
    truth = {k: v for k, v in scene.truth["non_scan_baskets"].items()}
    reported = run.incidents_by_basket()
    unjudged = {o.basket_id for o in run.unjudged}
    score = Score()
    false_positives: List[str] = []
    missed: List[str] = []
    for basket_id in sorted(set(truth) | set(reported)):
        real = basket_id in truth
        found = basket_id in reported
        if real and found:
            score += Score(true_positives=1)
        elif found and not real:
            score += Score(false_positives=1)
            false_positives.append(basket_id)
        elif real and not found and basket_id not in unjudged:
            score += Score(false_negatives=1)
            missed.append(basket_id)
    return score, false_positives, missed


# ==========================================================================
# The fixtures have to be sound before anything measured against them counts
# ==========================================================================


def test_every_scene_loads_and_names_itself() -> None:
    assert set(scene_names()) == set(STREAM_DIGESTS)
    for name in scene_names():
        scene = load_scene(name)
        assert scene.scene_id == name
        assert scene.raw["doc"].strip(), f"{name}: a fixture needs to say what it is"
        assert scene.truth.get("note", "").strip(), (
            f"{name}: ground truth with no note is ground truth nobody can audit"
        )


@pytest.mark.parametrize("name", TILL_SCENES)
def test_the_labels_match_the_stimulus_they_claim_to_describe(name: str) -> None:
    """A fixture that describes a scene it does not contain measures nothing."""
    scene = load_scene(name)
    per_basket = scene.basket_truth()
    drawn = scene.items_by_basket()
    for basket_id, truth in per_basket.items():
        assert drawn.get(basket_id, 0) == truth["items_on_belt"], (
            f"{name}/{basket_id}: ground truth says {truth['items_on_belt']} "
            f"items on the belt, the scene draws {drawn.get(basket_id, 0)}"
        )
    assert sum(t["items_on_belt"] for t in per_basket.values()) == scene.truth[
        "item_passes_total"
    ]
    stated = {b: n for b, n in scene.truth["non_scan_baskets"].items()}
    derived = {
        b: t["unscanned"] for b, t in per_basket.items() if t["unscanned"] > 0
    }
    assert stated == derived


@pytest.mark.parametrize("name", sorted(STREAM_DIGESTS))
def test_the_rendered_stream_is_byte_for_byte_reproducible(name: str) -> None:
    """Rule 1 from docs/architecture.md, applied to a fixture.

    A precision figure measured against frames that are not the same frames
    every run is not a measurement.
    """
    scene = load_scene(name)
    if scene.kind == "till":
        _, run = till_run(name)
    else:
        run = run_rule_scene(scene, [])
    assert run.digest == STREAM_DIGESTS[name]


# ==========================================================================
# Non-scan: the number that matters
# ==========================================================================


def test_an_honest_till_produces_no_incidents_at_all() -> None:
    """The precision fixture. Anything here is a false accusation."""
    scene, run = till_run("till_lane_clean")
    assert run.incidents == [], [i.basket_id for i in run.incidents]
    assert len(run.passes) == scene.truth["item_passes_total"]


def test_every_item_on_the_belt_is_counted() -> None:
    """Under-counting is the failure that makes a dishonest till look clean."""
    for name in ("till_lane_clean", "till_lane_nonscan", "till_lane_clock_skew"):
        scene, run = till_run(name)
        assert len(run.passes) == scene.truth["item_passes_total"], name


def test_the_two_frame_spurious_blobs_never_reach_a_rule() -> None:
    """`min_hits` confirmation is what stands between a moth and an accusation."""
    scene, run = till_run("till_lane_clean")
    assert scene.false_blobs, "this fixture is supposed to contain false blobs"
    assert len(run.passes) == scene.truth["item_passes_total"]


def test_non_scan_precision_is_perfect_across_every_till_fixture() -> None:
    """No basket that ground truth calls clean is ever reported.

    This is the assertion that is allowed to be absolute. A missed non-scan
    costs the shop a packet of rice; a false one is an accusation of theft
    against a named person that cannot be withdrawn.
    """
    total = Score()
    detail = []
    for name in TILL_SCENES:
        scene, run = till_run(name)
        score, false_positives, missed = score_till(scene, run)
        total += score
        detail.append(f"{name}: {score} fp={false_positives} missed={missed}")
        assert false_positives == [], f"{name} falsely reported {false_positives}"
    assert total.precision == 1.0, "\n".join(detail)
    assert total.true_positives >= 4, "\n".join(detail)


def test_non_scan_recall_is_measured_and_is_not_one() -> None:
    """Three of the four unscanned baskets are found, and the fourth is known.

    b6's unscanned item is occluded for its whole run, so the fixture detector
    scores it around 0.51 and the correlator drops it below `min_confidence`.
    That is the intended behaviour and it is the reason recall is 0.75 here
    rather than 1.0. A suite that reported 1.0 by quietly leaving that case out
    would be describing a system that does not exist.
    """
    scene, run = till_run("till_lane_nonscan")
    score, false_positives, missed = score_till(scene, run)
    assert false_positives == []
    assert score.true_positives == 3
    assert missed == scene.raw["known_limitations"]["expected_missed_baskets"]
    assert score.recall == pytest.approx(0.75)
    dropped = sum(o.passes_dropped_low_confidence for o in run.outcomes)
    assert dropped == 1, "the miss must be a confidence drop, not a lost track"


def test_the_rupee_figure_and_its_basis_travel_together() -> None:
    scene, run = till_run("till_lane_nonscan")
    by_basket = run.incidents_by_basket()
    # b4 is the void-after-scan pattern: the till rang the item, the item went
    # into the bag, the line came off the bill. The only case with an exact price.
    assert by_basket["b4"].rupee_basis == "pos_exact"
    assert by_basket["b4"].rupees == 38.0
    # b2 and b3 are priced from what the rest of the basket cost per item.
    assert by_basket["b2"].rupee_basis == "basket_mean"
    assert by_basket["b3"].unscanned_count == 2
    for incident in run.incidents:
        assert incident.rupees is None or incident.rupees > 0
        assert incident.rupee_basis in {
            "pos_exact", "basket_mean", "site_median", "unpriced"
        }


def test_every_incident_arrives_with_five_seconds_of_footage() -> None:
    """An incident without a clip is an assertion, and nobody acts on one."""
    _, run = till_run("till_lane_nonscan")
    assert run.incidents
    for incident in run.incidents:
        assert incident.clip is not None, incident.basket_id
        assert incident.clip.truncated is False
        assert incident.clip.duration == pytest.approx(5.0, abs=0.2)
        assert incident.clip.start_ts <= incident.at_ts <= incident.clip.end_ts


def test_a_four_second_till_clock_costs_nothing_when_it_is_measured() -> None:
    scene, run = till_run("till_lane_clock_skew")
    score, false_positives, missed = score_till(scene, run)
    assert (false_positives, missed) == ([], [])
    assert score.precision == 1.0 and score.recall == 1.0
    applied = [o.skew_applied_s for o in run.outcomes if o.incident]
    assert applied and all(
        a == pytest.approx(4.0, abs=0.3) for a in applied
    ), applied


def test_the_same_till_without_skew_correction_accuses_everybody() -> None:
    """The control case, and the reason the calibration exists.

    Nothing about the shop changes: the same items, the same honest cashier,
    the same POS export. Only the correction is switched off, and the feature
    turns into three false accusations out of four baskets.
    """
    scene, run = till_run("till_lane_clock_skew", False)
    score, false_positives, _missed = score_till(scene, run)
    assert len(false_positives) >= 2, false_positives
    assert score.precision <= 0.4, str(score)
    # The one basket it gets "right" it gets right by accident: with a four
    # second offset the passes have been shuffled into the wrong baskets
    # altogether, and b3 happens to end up short. That is the worst shape this
    # failure can take -- every number in the report is self-consistent and
    # every one of them is about the wrong customer.


def test_a_stream_gap_makes_the_box_decline_rather_than_report() -> None:
    scene, run = till_run("till_lane_stream_gap")
    assert run.incidents == []
    codes = [o.unjudged for o in run.unjudged]
    assert "stream_gap" in codes
    reason = [o.unjudged_reason for o in run.unjudged if o.unjudged == "stream_gap"][0]
    assert "unreliable in both directions" in reason


def test_the_first_basket_at_an_unmeasured_till_is_not_judged() -> None:
    """Held, then judged once the clock is pinned -- not judged on a guess."""
    scene = load_scene("till_lane_clock_skew")
    run = run_till_scene(scene, LIVE_TUNING)
    assert [o.basket_id for o in run.outcomes] == ["b1", "b2", "b3", "b4"]
    assert run.outcomes[0].incident is None


def test_the_accuracy_summary() -> None:
    """One table, printed, with the caveat attached to it.

    Printed rather than only asserted because the numbers are the deliverable
    of this file, and a reviewer should be able to read them without running a
    debugger -- and should read the sentence underneath them.
    """
    total = Score()
    rows = []
    for name in TILL_SCENES:
        scene, run = till_run(name)
        score, _fp, _missed = score_till(scene, run)
        total += score
        rows.append(f"  {name:24s} {score}")
    lines = [
        "",
        "NON-SCAN, SCORED PER BASKET AGAINST HAND-WRITTEN LABELS",
        *rows,
        f"  {'ALL FIXTURES':24s} {total}",
        "",
        "SYNTHETIC FIXTURES. Rectangles on a grey background, found by a colour",
        "search. Not a model, not a camera, not a shop. These figures say the",
        "correlator does the right thing with imperfect detections; they say",
        "nothing about detection on real footage. See docs/phase-6-review.md.",
        "",
    ]
    report = "\n".join(lines)
    # The caveat is asserted, not just printed. A summary that could lose its
    # provenance while keeping its numbers is the exact artefact that ends up
    # in a slide deck.
    assert "SYNTHETIC FIXTURES" in report
    assert "docs/phase-6-review.md" in report
    print(report)  # visible with `pytest -s`
    assert total.precision == 1.0
    assert total.recall >= 0.75


# ==========================================================================
# Footfall and queue
# ==========================================================================


@functools.lru_cache(maxsize=None)
def floor_run():
    scene = load_scene("store_floor")
    footfall = FootfallRule(
        "floor.door", scene.line("door"), FootfallTuning(bucket_s=10.0)
    )
    queue = QueueRule(
        "floor.queue",
        scene.zone("queue"),
        QueueTuning(
            threshold=3,
            sustain_s=5.0,
            release_below=1,
            release_s=5.0,
            cooldown_s=60.0,
            service_s=40.0,
        ),
    )
    return scene, run_rule_scene(scene, [footfall, queue]), footfall, queue


def test_footfall_counts_both_directions_exactly() -> None:
    scene, run, footfall, _queue = floor_run()
    truth = scene.truth
    assert footfall.entered == truth["footfall_in"]
    assert footfall.exited == truth["footfall_out"]
    assert footfall.occupancy == truth["final_occupancy"]
    assert len(run.of_kind(Kind.FOOTFALL_CROSSED)) == (
        truth["footfall_in"] + truth["footfall_out"]
    )


def test_occupancy_never_silently_goes_negative() -> None:
    """A clamped negative occupancy is a dashboard that has been wrong for hours."""
    _scene, _run, footfall, _queue = floor_run()
    assert footfall.floored == 0
    assert footfall.occupancy >= 0


def test_footfall_buckets_add_up_to_the_crossings() -> None:
    scene, _run, footfall, _queue = floor_run()
    buckets = footfall.buckets()
    assert buckets
    assert sum(b.entered for b in buckets) == scene.truth["footfall_in"]
    assert sum(b.exited for b in buckets) == scene.truth["footfall_out"]
    assert buckets[-1].occupancy == scene.truth["final_occupancy"]


def test_the_queue_is_reported_once_it_has_lasted_and_once_it_clears() -> None:
    scene, run, _footfall, queue = floor_run()
    truth = scene.truth
    long_events = run.of_kind(Kind.QUEUE_LONG)
    cleared = run.of_kind(Kind.QUEUE_CLEARED)
    assert len(long_events) == truth["queue_long_events"]
    assert len(cleared) == truth["queue_cleared_events"]
    assert queue.longest == truth["queue_max_length"]
    low, high = truth["expected_queue_long_between_s"]
    assert low <= long_events[0].ts <= high
    low, high = truth["expected_queue_cleared_between_s"]
    assert low <= cleared[0].ts <= high


def test_a_wait_estimate_is_refused_when_nobody_measured_the_service_rate() -> None:
    """A queue screen promising seven minutes from an invented number is a
    promise the shop breaks in front of the customer standing in the queue."""
    scene = load_scene("store_floor")
    queue = QueueRule(
        "floor.queue",
        scene.zone("queue"),
        QueueTuning(threshold=3, sustain_s=5.0, release_below=1, release_s=5.0),
    )
    run = run_rule_scene(scene, [queue])
    event = run.of_kind(Kind.QUEUE_LONG)[0]
    assert event.detail["wait_s"] is None
    assert "no service_s" in event.detail["wait_basis"]


# ==========================================================================
# Shelf gaps
# ==========================================================================


def test_a_shelf_gap_survives_a_shopper_standing_in_front_of_it() -> None:
    scene = load_scene("shelf_aisle")
    rule = ShelfGapRule(
        "aisle.shelf", scene.zone("shelf"), ShelfTuning(persist_s=10.0, cooldown_s=60.0)
    )
    run = run_rule_scene(scene, [rule])
    truth = scene.truth
    gaps = run.of_kind(Kind.SHELF_GAP)
    restocks = run.of_kind(Kind.SHELF_RESTOCKED)
    assert len(gaps) == truth["shelf_gap_events"]
    assert len(restocks) == truth["shelf_restocked_events"]
    low, high = truth["expected_gap_event_between_s"]
    assert low <= gaps[0].ts <= high, gaps[0].ts
    low, high = truth["expected_restock_between_s"]
    assert low <= restocks[0].ts <= high
    assert rule.occluded_frames > 0, "the fixture is supposed to occlude the shelf"


def test_without_the_occlusion_rule_the_same_gap_is_reported_three_seconds_late() -> None:
    """The control case for the abstention.

    Counting the occlusion as "the shelf is full" restarts the persist timer
    every time a shopper walks away. On a fixture with five seconds of occlusion
    that is a three-second delay; on a busy aisle at 6 p.m. it is a gap that is
    never reported, and the aisle where it matters is the busy one.
    """
    scene = load_scene("shelf_aisle")
    rule = ShelfGapRule(
        "aisle.shelf",
        scene.zone("shelf"),
        ShelfTuning(
            persist_s=10.0, cooldown_s=60.0, ignore_while_occluded=False,
            vanish_grace_s=0.5,
        ),
    )
    run = run_rule_scene(scene, [rule])
    naive = run.of_kind(Kind.SHELF_GAP)
    assert len(naive) == 1
    low, high = scene.truth["expected_gap_event_between_s"]
    assert naive[0].ts > high, (
        "the control is supposed to be later than the tuned rule; if it is not, "
        "the occlusion handling is not doing anything"
    )


# ==========================================================================
# PPE
# ==========================================================================


@functools.lru_cache(maxsize=None)
def bay_run():
    scene = load_scene("after_hours")
    ppe = PpeRule(
        "bay.ppe",
        scene.zone("ppe_bay"),
        PpeTuning(grace_s=2.0, cooldown_s=5.0),
        frame_size=(scene.width, scene.height),
    )
    after_hours = AfterHoursRule("bay.floor", scene.zone("floor"), AfterHoursTuning())
    return scene, run_rule_scene(scene, [ppe, after_hours]), ppe, after_hours


def test_the_worker_without_a_helmet_is_reported_and_the_one_with_one_is_not() -> None:
    scene, run, ppe, _ah = bay_run()
    violations = run.of_kind(Kind.PPE_VIOLATION)
    assert len(violations) == scene.truth["ppe_violations"]
    low, high = scene.truth["expected_ppe_violation_between_s"]
    assert low <= violations[0].ts <= high
    assert violations[0].detail["missing"] == ["helmet"]
    assert ppe.compliant_seen > 0, "pB wears a helmet and must be seen to"


def test_a_worker_the_camera_cannot_see_all_of_is_abstained_on() -> None:
    """pC has no helmet and is never reported, because they are half out of shot.

    Reporting them would be a violation notice against a supervisor every time
    they walk past the edge of frame, and after the third one nobody reads any
    of them.
    """
    scene, run, ppe, _ah = bay_run()
    assert scene.truth["ppe_abstentions_expected"] is True
    assert ppe.abstained > 0
    assert len(run.of_kind(Kind.PPE_VIOLATION)) == 1


# ==========================================================================
# After hours
# ==========================================================================


def test_movement_in_a_shut_shop_is_reported_once() -> None:
    scene, run, _ppe, after_hours = bay_run()
    events = run.of_kind(Kind.AFTER_HOURS_MOTION)
    assert len(events) == scene.truth["after_hours_events_with_cooldown"]
    assert events[0].detail["local_minute"] == 150  # 02:30 local
    assert after_hours.inside_open_hours == 0


def test_the_same_movement_during_opening_hours_is_reported_never() -> None:
    """The control. Without it the rule could be firing on any person at all."""
    scene = load_scene("after_hours")
    midday = Scene(
        raw={**scene.raw, "wall_start": scene.wall_start + 12 * 3600}, path=scene.path
    )
    rule = AfterHoursRule("bay.floor", midday.zone("floor"), AfterHoursTuning())
    run = run_rule_scene(midday, [rule])
    assert run.of_kind(Kind.AFTER_HOURS_MOTION) == []
    assert rule.inside_open_hours > 0


def test_the_calendar_the_rule_reads_is_not_the_hosts() -> None:
    """`datetime.fromtimestamp` would read the box's timezone, which on a
    freshly imaged RK3588 is UTC whatever the shop's address says."""
    # 1970-01-01 00:00 UTC was a Thursday; +05:30 makes it 05:30 local.
    assert local_minutes(0.0, 330) == ("thu", 330, "1970-01-01")
    # And the offset can push the local date back a day.
    assert local_minutes(0.0, -60)[2] == "1969-12-31"
    assert local_minutes(1_786_000_000.0, 330)[0] in {
        "mon", "tue", "wed", "thu", "fri", "sat", "sun"
    }


def test_a_holiday_closes_the_shop_regardless_of_the_weekday() -> None:
    scene = load_scene("after_hours")
    weekday, _minute, date = local_minutes(scene.wall_start, 330)
    tuning = AfterHoursTuning(
        hours={day: [0, 1440] for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")},
        holidays=(date,),
    )
    rule = AfterHoursRule("bay.floor", scene.zone("floor"), tuning)
    assert rule.is_closed(scene.wall_start) is True
    without_holiday = AfterHoursRule(
        "bay.floor",
        scene.zone("floor"),
        AfterHoursTuning(
            hours={
                day: [0, 1440]
                for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
            }
        ),
    )
    assert without_holiday.is_closed(scene.wall_start) is False
    assert weekday  # used in the message if this ever fails


# ==========================================================================
# Attendance
# ==========================================================================


def test_attendance_names_nobody_when_the_box_has_no_face_gallery() -> None:
    """The honest default, and it is still useful.

    Timed in/out punches at the staff door, for a human to attach names to, is
    strictly better than the paper register it replaces and involves no
    biometric data at all.
    """
    scene = load_scene("store_floor")
    rule = AttendanceRule(
        "floor.staffdoor",
        scene.line("door"),
        AttendanceTuning(repeat_lockout_s=1.0),
        matcher=NullIdentityMatcher(),
    )
    run = run_rule_scene(scene, [rule])
    punches = rule.punches
    truth = scene.truth
    assert len(punches) == truth["footfall_in"] + truth["footfall_out"]
    assert all(not p.identified for p in punches)
    assert rule.unidentified == len(punches)
    assert all("no enrolled gallery" in p.unidentified_reason for p in punches)
    assert len(run.of_kind(Kind.ATTENDANCE_PUNCH)) == len(punches)


def test_a_punch_is_named_only_when_the_match_is_close_and_unambiguous() -> None:
    """Three separate reasons to refuse a name, all exercised here.

    Attendance drives pay. A punch on the wrong person docks one person's wages
    and credits another's, it surfaces at the end of the month, and it surfaces
    because the underpaid person noticed. There is no confidence level at which
    guessing beats an empty cell somebody fills in.
    """
    scene = load_scene("store_floor")
    answers = [
        IdentityMatch("s-anu", "Anu", 0.20, 0.55),    # comfortable
        None,                                          # not in the gallery
        IdentityMatch("s-anu", "Anu", 0.21, 0.60),    # comfortable
        IdentityMatch("s-x", "Someone", 0.50, 0.90),  # too far away
        IdentityMatch("s-y", "Twin A", 0.30, 0.33),   # margin too small
        IdentityMatch("s-biju", "Biju", 0.15, 0.70),
        IdentityMatch("s-biju", "Biju", 0.16, 0.72),
    ]
    rule = AttendanceRule(
        "floor.staffdoor",
        scene.line("door"),
        AttendanceTuning(repeat_lockout_s=1.0),
        matcher=ScriptedIdentityMatcher(answers),
    )
    run_rule_scene(scene, [rule])
    punches = rule.punches
    assert len(punches) == 7
    named = [p for p in punches if p.identified]
    unnamed = [p for p in punches if not p.identified]
    assert len({p.track_id for p in punches}) == 7, (
        "each walker must be its own track, or this test is measuring the "
        "tracker merging two people rather than the rule naming one"
    )
    assert len(named) == 4
    assert {p.staff_id for p in named} == {"s-anu", "s-biju"}
    assert len(unnamed) == 3
    reasons = " ".join(p.unidentified_reason for p in unnamed)
    assert "no enrolled gallery" in reasons      # answer 2
    assert "past the" in reasons                 # answer 4: distance
    assert "too small to tell them apart" in reasons  # answer 5: margin
    assert [p.direction for p in punches] == [
        "in", "in", "out", "in", "in", "out", "in"
    ]


def test_the_same_person_through_the_door_twice_is_one_punch() -> None:
    scene = load_scene("store_floor")
    answers = [IdentityMatch("s-anu", "Anu", 0.2, 0.6)] * 8
    rule = AttendanceRule(
        "floor.staffdoor",
        scene.line("door"),
        AttendanceTuning(repeat_lockout_s=600.0),
        matcher=ScriptedIdentityMatcher(answers),
    )
    run_rule_scene(scene, [rule])
    # Five "in" crossings and two "out", all resolved to one person, inside one
    # ten-minute lockout: one punch each way.
    assert len(rule.punches) == 2
    assert {p.direction for p in rule.punches} == {"in", "out"}
    assert rule.lockout_suppressed == 5
