"""The wiring between the pipeline, the rules and the till — the seams.

Everything here is about a join that existed only in a test harness before,
which is the worst place for a join to exist: the mechanism was proved and the
product still could not run it. Three joins are covered.

1. **A stream gap reaches the rules and the correlator.** `CameraPipeline`
   reset the tracker on a gap and told nothing else. The scan line taints the
   passes that follow a gap because a re-acquired subject gets a new track id
   and one item crosses twice; the correlator refuses to judge a basket
   containing a gap at all. Neither was ever told in production, so both
   protections were dead on a real box while passing in the fixtures.
2. **Passes reach the correlator at all.** Nothing in the shipped package
   drained `ScanLineRule.pending` into `NonScanCorrelator`. A box would have
   counted every item and thrown all of them away, and reported every basket in
   the shop as clean — which is indistinguishable from a shop with nothing
   wrong in it.
3. **The retail rules can be built from a config file.** They were constructed
   in Python, so commissioning a site meant editing source on the box.

Run:
    PYTHONPATH=edge-vision python -m pytest edge-vision/tests/test_wiring.py -q
"""

from __future__ import annotations

import os
import sys
from typing import List, Optional, Sequence

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
EDGE_VISION = os.path.dirname(HERE)
for path in (EDGE_VISION, HERE):
    if path not in sys.path:
        sys.path.insert(0, path)

from pipeline.build import (  # noqa: E402
    build_camera,
    build_rules,
    build_scan_line,
    build_till,
    load_tuning,
)
from pipeline.clock import ManualClock  # noqa: E402
from pipeline.config import (  # noqa: E402
    CameraConfig,
    ConfigError,
    SiteConfig,
    TillConfig,
)
from pipeline.events import Event, MemorySink  # noqa: E402
from pipeline.geometry import Segment  # noqa: E402
from pipeline.pipeline import CameraPipeline, PipelineObserver  # noqa: E402
from pipeline.rules import (  # noqa: E402
    AfterHoursRule,
    AttendanceRule,
    FootfallRule,
    NonScanCorrelator,
    PpeRule,
    QueueRule,
    ScanLineRule,
    ShelfGapRule,
    SiteTuning,
    TuningStore,
    ZoneRule,
)
from pipeline.rules.nonscan import NonScanTuning, PosBasket, PosLineItem  # noqa: E402
from pipeline.rules.kinds import RetailEventKind  # noqa: E402
from pipeline.till import TillLane  # noqa: E402
from pipeline.tracker import IoUTracker  # noqa: E402
from pipeline.types import BBox, Detection, Frame, PixelFormat  # noqa: E402

CAMERA = "till-cam"
TILL = "till-1"
SITE = "wiring-site"
WALL = 1_786_000_000.0
#: Bottom-to-top, so "forward" is the +x side: the way items travel down a belt.
SCAN = Segment("scan", (160, 178), (160, 20))


# ==========================================================================
# Helpers
# ==========================================================================


def frame(seq: int, *, fps: float = 10.0, gap: bool = False) -> Frame:
    return Frame(
        camera_id=CAMERA,
        seq=seq,
        ts=seq / fps,
        width=320,
        height=180,
        pixel_format=PixelFormat.OPAQUE,
        data=b"",
        gap_before=gap,
    )


def item_det(x: float, *, score: float = 0.95) -> Detection:
    return Detection(label="item", score=score, box=BBox(x - 12, 80, x + 12, 100))


class FixedDetector:
    """Emits whatever the script says for each frame sequence number.

    A local detector rather than a fixture import: this file is about wiring,
    and a detector whose output is a literal list keeps the assertions about
    the wiring rather than about detection.
    """

    def __init__(self, script: dict, labels: Sequence[str] = ("item", "person")):
        from models.base import DetectorSpec

        self.spec = DetectorSpec(
            name="fixed", licence="Apache-2.0", labels=tuple(labels)
        )
        self.script = script
        self.loaded = False

    def load(self) -> None:
        self.loaded = True

    def close(self) -> None:
        self.loaded = False

    def detect(self, frame: Frame) -> List[Detection]:
        return list(self.script.get(frame.seq, []))


def a_basket(opened: float, closed: float, count: int, *, basket_id: str = "b1"):
    return PosBasket(
        basket_id=basket_id,
        site_id=SITE,
        till_id=TILL,
        opened_at=WALL + opened,
        closed_at=WALL + closed,
        lines=tuple(
            PosLineItem(
                sku=f"SKU{i}",
                description=f"item {i}",
                quantity=1,
                rupees=100.0,
                at=WALL + opened + i,
                voided=False,
            )
            for i in range(count)
        ),
        cashier_id="c-ravi",
        cashier_name="Ravi Menon",
    )


def a_lane(**kwargs) -> TillLane:
    rule = ScanLineRule("scan", SCAN, till_id=TILL, **kwargs)
    correlator = NonScanCorrelator(
        site_id=SITE, till_id=TILL, camera_id=CAMERA, tuning=NonScanTuning()
    )
    correlator.skew.calibrate_to(0.0)
    return TillLane(rule, correlator)


def camera_dict(**over) -> dict:
    base = {
        "camera_id": CAMERA,
        "source": {"url": "rtsp://cam/1", "width": 320, "height": 180},
        "detector": {"backend": "null"},
    }
    base.update(over)
    return base


# ==========================================================================
# 1. A stream gap reaches everything that needs it
# ==========================================================================


def test_the_pipeline_tells_every_rule_about_a_stream_gap() -> None:
    """The fix. Before it, only the tracker was told.

    A scan line that is not told about a gap counts a re-acquired item's second
    crossing as a second item, and the correlator turns the extra count into an
    accusation with a clip that shows one perfectly ordinary customer.
    """
    rule = ScanLineRule("scan", SCAN, till_id=TILL)
    pipeline = CameraPipeline(
        CAMERA,
        detector=FixedDetector({}),
        rules=[rule],
        sink=MemorySink(),
        clock=ManualClock(wall_start=WALL),
    )
    pipeline.start()
    pipeline.process(frame(0))
    assert rule._gap_ts is None
    pipeline.process(frame(1, gap=True))
    assert rule._gap_ts == pytest.approx(0.1)


def test_a_rule_that_does_not_care_about_gaps_is_unharmed() -> None:
    """The hook is on the base class, so every rule receives it.

    That is the point: a rule added later inherits the notification rather than
    silently never getting one because nobody remembered to special-case it.
    """
    zone = ZoneRule("z", __import__("pipeline.geometry", fromlist=["Polygon"]).Polygon(
        "z", [(0, 0), (320, 0), (320, 180), (0, 180)]
    ))
    pipeline = CameraPipeline(
        CAMERA,
        detector=FixedDetector({}),
        rules=[zone],
        sink=MemorySink(),
        clock=ManualClock(wall_start=WALL),
    )
    pipeline.start()
    events = pipeline.process(frame(1, gap=True))
    assert [e.detail.get("stream_gap") for e in events] == [True]


def test_the_correlator_hears_about_a_gap_through_the_lane() -> None:
    """The correlator is not a rule, so it is told by the observer.

    Both halves matter and they are different: the rule taints the next few
    passes, the correlator refuses to judge the basket at all.
    """
    lane = a_lane()
    pipeline = CameraPipeline(
        CAMERA,
        detector=FixedDetector({}),
        rules=[lane.rule],
        sink=MemorySink(),
        clock=ManualClock(wall_start=WALL),
        observers=[lane],
    )
    pipeline.start()
    pipeline.process(frame(0))
    pipeline.process(frame(1, gap=True))
    assert lane.gaps_seen == 1
    assert lane.correlator._gaps == [pytest.approx(WALL)]


def test_a_basket_spanning_a_gap_is_refused_rather_than_judged() -> None:
    """End to end through the pipeline, with no hand-written driving loop.

    This is the failure the whole file exists for: before the wiring, this
    basket was judged, the split track counted twice, and an honest cashier was
    reported for an item that never existed.
    """
    xs = [None] * 3 + list(range(60, 280, 12))
    script = {seq: ([] if x is None else [item_det(x)]) for seq, x in enumerate(xs)}
    lane = a_lane()
    clock = ManualClock(wall_start=WALL)
    pipeline = CameraPipeline(
        CAMERA,
        detector=FixedDetector(script),
        rules=[lane.rule],
        sink=MemorySink(),
        tracker=IoUTracker(iou_threshold=0.2, min_hits=3, max_age_s=1.0),
        clock=clock,
        observers=[lane],
    )
    pipeline.start()
    for seq in range(len(xs)):
        clock.advance(0.1)
        pipeline.process(frame(seq, gap=(seq == 5)))

    # The rule tainted the pass, and the correlator recorded the gap. Both
    # halves came from the pipeline, not from this test.
    assert [p.after_gap for p in lane.correlator._passes] == [True]
    assert lane.correlator._gaps

    events = lane.ingest_basket(a_basket(0.0, 2.5, 1)) + lane.flush()
    codes = [e.detail.get("code") for e in events]
    assert codes == ["stream_gap"], codes
    assert not [e for e in events if e.kind == RetailEventKind.NON_SCAN]


# ==========================================================================
# 2. Passes reach the correlator without a hand-written loop
# ==========================================================================


def test_the_lane_drains_the_scan_line_into_the_correlator_every_frame() -> None:
    xs = [None] * 3 + list(range(60, 280, 12))
    script = {
        seq: ([] if x is None else [item_det(x)]) for seq, x in enumerate(xs)
    }
    lane = a_lane()
    clock = ManualClock(wall_start=WALL)
    pipeline = CameraPipeline(
        CAMERA,
        detector=FixedDetector(script),
        rules=[lane.rule],
        sink=MemorySink(),
        tracker=IoUTracker(iou_threshold=0.2, min_hits=3, max_age_s=1.0),
        clock=clock,
        observers=[lane],
    )
    pipeline.start()
    for seq in range(len(xs)):
        clock.advance(0.1)
        pipeline.process(frame(seq))
    assert lane.passes_seen == 1
    # And it landed in the correlator, not just in the counter.
    assert len(lane.correlator._passes) == 1
    # Drained, so the rule is not holding a second copy to hand out again.
    assert lane.rule.pending == []


def test_an_unpaired_pass_becomes_an_incident_through_the_lane() -> None:
    """Two items down the belt, one line rung: one unaccounted item.

    Advisory, because `NonScanTuning`'s defaults are a new site's defaults and
    a new site accuses nobody. The event still exists and is still journalled;
    that is the feed a manager tunes against.
    """
    xs = (
        [None] * 3
        + list(range(60, 280, 12))
        + [None] * 3
        + list(range(60, 280, 12))
    )
    script = {seq: ([] if x is None else [item_det(x)]) for seq, x in enumerate(xs)}
    lane = a_lane()
    clock = ManualClock(wall_start=WALL)
    pipeline = CameraPipeline(
        CAMERA,
        detector=FixedDetector(script),
        rules=[lane.rule],
        sink=MemorySink(),
        tracker=IoUTracker(iou_threshold=0.2, min_hits=3, max_age_s=1.0),
        clock=clock,
        observers=[lane],
    )
    pipeline.start()
    for seq in range(len(xs)):
        clock.advance(0.1)
        pipeline.process(frame(seq))
    assert lane.passes_seen == 2

    events = lane.ingest_basket(a_basket(0.0, 4.5, 1)) + lane.flush()
    incidents = [e for e in events if e.kind == RetailEventKind.NON_SCAN]
    assert len(incidents) == 1
    detail = incidents[0].detail
    assert detail["items_seen"] == 2
    assert detail["items_scanned"] == 1
    assert detail["unscanned_count"] == 1
    # A new site is in advisory and the cashier is not named. Both are
    # `NonScanTuning`'s defaults, and this is the assertion that keeps them so.
    assert detail["advisory"] is True
    assert "cashier_name" not in detail
    assert detail["rupees"] == 100.0
    assert detail["rupee_basis"] == "basket_mean"


def test_a_clean_basket_produces_no_event_at_all() -> None:
    """Most baskets. A journal with one line per honest customer is unreadable."""
    lane = a_lane()
    assert lane.ingest_basket(a_basket(0.0, 2.0, 0)) == []
    assert lane.flush() == []


def test_a_lane_refuses_a_correlator_for_a_different_till() -> None:
    rule = ScanLineRule("scan", SCAN, till_id="till-1")
    other = NonScanCorrelator(
        site_id=SITE, till_id="till-2", camera_id=CAMERA, tuning=NonScanTuning()
    )
    with pytest.raises(ValueError, match="till 'till-2'"):
        TillLane(rule, other)


def test_the_lane_reports_a_till_that_saw_nothing() -> None:
    """Zero passes after a shift is a camera pointed at the wrong thing.

    From every other angle it looks exactly like an honest till, which is why
    the count is in the health stats rather than inferred from the absence of
    incidents.
    """
    lane = a_lane()
    assert lane.stats()["passes_seen"] == 0
    assert lane.stats()["till_id"] == TILL


def test_an_observer_can_emit_into_the_same_batch() -> None:
    """`on_frame` returns events and they go through the pipeline's sink.

    A correlator that decided an incident on this frame must have it journalled
    before the next frame is read, not queued for a caller to remember.
    """

    class Noisy(PipelineObserver):
        def on_frame(self, camera_id, frame, wall_ts):
            if frame.seq == 2:
                return [
                    Event(
                        kind=RetailEventKind.NON_SCAN_UNJUDGED,
                        camera_id=camera_id,
                        ts=frame.ts,
                        wall_ts=wall_ts,
                        detail={"code": "test"},
                    )
                ]
            return ()

    sink = MemorySink()
    pipeline = CameraPipeline(
        CAMERA,
        detector=FixedDetector({}),
        rules=[],
        sink=sink,
        clock=ManualClock(wall_start=WALL),
        observers=[Noisy()],
    )
    pipeline.start()
    pipeline.process(frame(1))
    assert sink.events == []
    pipeline.process(frame(2))
    assert [e.detail["code"] for e in sink.events] == ["test"]
    assert pipeline.stats.events == 1


# ==========================================================================
# 3. The retail rules, from a config file
# ==========================================================================


RETAIL_YAML = {
    "footfall": {"name": "entrance", "points": [[10, 0], [10, 180]]},
    "queue": {"name": "lane", "points": [[100, 20], [300, 20], [300, 160], [100, 160]]},
    "shelf": {
        "name": "aisle3",
        "points": [[0, 0], [80, 0], [80, 80], [0, 80]],
        "labels": ["shelf_gap"],
        "occluder_labels": ["person"],
    },
    "ppe": {"name": "prep", "points": [[200, 0], [320, 0], [320, 90], [200, 90]]},
    "after_hours": {"name": "floor", "points": [[0, 0], [320, 0], [320, 180], [0, 180]]},
    "attendance": {"name": "staff_door", "points": [[300, 0], [300, 180]]},
}


def test_every_retail_rule_can_be_built_from_configuration() -> None:
    """Before this, commissioning a site meant editing Python on the box."""
    config = CameraConfig.from_dict(camera_dict(retail=RETAIL_YAML))
    rules = build_rules(config)
    by_type = {type(r) for r in rules}
    assert by_type == {
        FootfallRule,
        QueueRule,
        ShelfGapRule,
        PpeRule,
        AfterHoursRule,
        AttendanceRule,
    }
    ids = [r.rule_id for r in rules]
    assert f"{CAMERA}.footfall.entrance" in ids
    assert f"{CAMERA}.attendance.staff_door" in ids


def test_a_retail_rule_takes_its_thresholds_from_the_site_tuning() -> None:
    """Geometry is an install fact; a threshold is a decision somebody signs for.

    They are configured in different files on purpose, and this proves the
    tuning file is the one that wins.
    """
    from pipeline.rules.tuning import QueueTuning

    tuning = SiteTuning(site_id=SITE, queue=QueueTuning(threshold=9, sustain_s=42.0))
    config = CameraConfig.from_dict(
        camera_dict(retail={"queue": RETAIL_YAML["queue"]})
    )
    [rule] = build_rules(config, tuning=tuning)
    assert isinstance(rule, QueueRule)
    assert rule.tuning.threshold == 9
    assert rule.tuning.sustain_s == 42.0


def test_an_untuned_site_gets_the_defaults_and_names_nobody() -> None:
    config = CameraConfig.from_dict(
        camera_dict(till={"till_id": TILL, "points": [[160, 178], [160, 20]]})
    )
    rules = build_rules(config)
    lane = build_till(
        config, rules, site_id=SITE, tuning=SiteTuning(site_id=SITE), clipper=None
    )
    assert lane is not None
    assert lane.correlator.tuning.advisory_only is True
    assert lane.correlator.tuning.attribute_to_cashier is False


def test_the_lane_drains_the_same_rule_object_the_pipeline_evaluates() -> None:
    """A second `ScanLineRule` would never see a frame.

    The till would then report every basket clean forever, which is the exact
    output of a working till and therefore invisible.
    """
    config = CameraConfig.from_dict(
        camera_dict(till={"till_id": TILL, "points": [[160, 178], [160, 20]]})
    )
    rules = build_rules(config)
    lane = build_till(
        config, rules, site_id=SITE, tuning=SiteTuning(site_id=SITE), clipper=None
    )
    scan = [r for r in rules if isinstance(r, ScanLineRule)]
    assert len(scan) == 1
    assert lane.rule is scan[0]


def test_build_camera_attaches_the_lane_as_an_observer() -> None:
    config = CameraConfig.from_dict(
        camera_dict(
            detector={"backend": "scripted", "labels": ["item", "person"]},
            till={"till_id": TILL, "points": [[160, 178], [160, 20]]},
            clips={"enabled": False},
        )
    )
    pipeline, _source = build_camera(
        config,
        MemorySink(),
        clock=ManualClock(wall_start=WALL),
        source=_NullSource(),
        site_id=SITE,
    )
    assert isinstance(pipeline.till, TillLane)
    assert pipeline.till in pipeline.observers
    assert pipeline.till.correlator.site_id == SITE
    assert pipeline.till.correlator.camera_id == CAMERA


def test_a_camera_with_no_till_has_no_lane() -> None:
    config = CameraConfig.from_dict(
        camera_dict(
            detector={"backend": "scripted", "labels": ["item", "person"]},
            zones=[{"name": "all", "points": [[0, 0], [320, 0], [320, 180], [0, 180]]}],
        )
    )
    pipeline, _ = build_camera(
        config, MemorySink(), clock=ManualClock(wall_start=WALL), source=_NullSource()
    )
    assert pipeline.till is None
    assert pipeline.observers == []


class _NullSource:
    def frames(self):
        return iter(())

    def close(self) -> None:
        pass


# ==========================================================================
# 4. Configuration that must be refused, not guessed at
# ==========================================================================


def test_a_scan_line_outside_the_frame_is_refused() -> None:
    """The commonest install mistake, and its symptom is a shop with no thefts."""
    with pytest.raises(ConfigError, match="scan line"):
        CameraConfig.from_dict(
            camera_dict(till={"till_id": TILL, "points": [[1600, 900], [1600, 20]]})
        )


def test_a_scan_line_needs_exactly_two_points() -> None:
    with pytest.raises(ConfigError, match="exactly two points"):
        CameraConfig.from_dict(
            camera_dict(till={"till_id": TILL, "points": [[10, 10], [20, 20], [30, 30]]})
        )


def test_a_scan_line_direction_of_any_is_refused() -> None:
    with pytest.raises(ConfigError, match="pulled back"):
        CameraConfig.from_dict(
            camera_dict(
                till={
                    "till_id": TILL,
                    "points": [[160, 178], [160, 20]],
                    "direction": "any",
                }
            )
        )


def test_a_retail_zone_needs_a_polygon_and_a_retail_line_needs_a_line() -> None:
    with pytest.raises(ConfigError, match="at least three points"):
        CameraConfig.from_dict(
            camera_dict(retail={"queue": {"name": "q", "points": [[0, 0], [10, 10]]}})
        )
    with pytest.raises(ConfigError, match="exactly 2 points"):
        CameraConfig.from_dict(
            camera_dict(
                retail={
                    "footfall": {
                        "name": "door",
                        "points": [[0, 0], [10, 10], [20, 20]],
                    }
                }
            )
        )


def test_an_unknown_retail_section_is_an_error_not_a_shrug() -> None:
    with pytest.raises(ConfigError, match="unknown key"):
        CameraConfig.from_dict(camera_dict(retail={"shoplifting": {"name": "x"}}))


def test_a_retail_shape_outside_the_frame_is_refused() -> None:
    with pytest.raises(ConfigError, match="retail queue"):
        CameraConfig.from_dict(
            camera_dict(
                retail={
                    "queue": {
                        "name": "lane",
                        "points": [[0, 0], [900, 0], [900, 900], [0, 900]],
                    }
                }
            )
        )


def test_a_camera_with_only_a_till_is_a_camera_with_a_rule() -> None:
    """A till camera has no zones and no lines and is not misconfigured."""
    config = CameraConfig.from_dict(
        camera_dict(till={"till_id": TILL, "points": [[160, 178], [160, 20]]})
    )
    assert config.till is not None
    assert config.zones == [] and config.lines == []


def test_one_till_on_two_cameras_is_refused() -> None:
    """Two correlators for one till each see half the items.

    Both then report the other half as unscanned, and the shop gets twice as
    many accusations as it has baskets.
    """
    cam_a = camera_dict(till={"till_id": TILL, "points": [[160, 178], [160, 20]]})
    cam_b = dict(cam_a)
    cam_b["camera_id"] = "till-cam-b"
    with pytest.raises(ConfigError, match="more than one camera"):
        SiteConfig.from_dict({"cameras": [cam_a, cam_b]})


def test_site_tuning_is_loaded_from_the_path_the_site_names(tmp_path) -> None:
    store = TuningStore([SiteTuning(site_id=SITE)])
    path = str(tmp_path / "tuning.yaml")
    store.dump(path)
    site = SiteConfig.from_dict(
        {
            "cameras": [camera_dict(zones=[{"name": "all", "points": [[0, 0], [320, 0], [320, 180], [0, 180]]}])],
            "site_id": SITE,
            "tuning_path": path,
        }
    )
    tuning = load_tuning(site)
    assert tuning.site_id == SITE
    assert tuning.fingerprint == SiteTuning(site_id=SITE).fingerprint


def test_a_site_with_no_tuning_file_runs_on_the_safe_defaults() -> None:
    site = SiteConfig.from_dict(
        {
            "cameras": [camera_dict(zones=[{"name": "all", "points": [[0, 0], [320, 0], [320, 180], [0, 180]]}])],
            "site_id": SITE,
        }
    )
    tuning = load_tuning(site)
    assert tuning.site_id == SITE
    assert tuning.non_scan.advisory_only is True


def test_the_scan_line_built_from_config_carries_its_settings() -> None:
    config = CameraConfig.from_dict(
        camera_dict(
            till={
                "till_id": TILL,
                "points": [[160, 178], [160, 20]],
                "direction": "reverse",
                "lockout_s": 1.25,
                "gap_taint_s": 4.5,
                "min_score": 0.6,
                "labels": ["item", "bottle"],
            }
        )
    )
    rule = build_scan_line(config, SiteTuning(site_id=SITE))
    assert isinstance(rule, ScanLineRule)
    assert rule.direction == "reverse"
    assert rule.lockout_s == 1.25
    assert rule.gap_taint_s == 4.5
    assert rule.min_score == 0.6
    assert rule.labels == ("item", "bottle")


# ==========================================================================
# 5. The shipped example, and the refusal that must survive all of this
# ==========================================================================


def test_the_shipped_example_config_loads_and_describes_a_till() -> None:
    """A worked example nobody validates is a worked example that drifts.

    It is also the only documentation of the `till:` and `retail:` sections
    that an installer will actually read.
    """
    from pipeline.config import load_site

    path = os.path.join(EDGE_VISION, "pipeline", "config.example.yaml")
    site = load_site(path)
    tills = [c.till for c in site.cameras if c.till is not None]
    assert len(tills) == 1
    assert tills[0].direction == "forward"
    retail = [c.retail.shapes() for c in site.cameras if c.retail.shapes()]
    assert retail, "the example should show at least one retail rule"
    # No tuning file, so the shipped defaults, so advisory. An example that
    # showed a live site would be an example somebody copies onto a new box.
    assert load_tuning(site).non_scan.advisory_only is True


def test_check_reports_the_till_and_the_tuning_in_force() -> None:
    """`check` is what an installer runs before leaving the shop.

    A section it does not echo back is a section they cannot tell apart from a
    typo'd key, and the advisory/live line is the one that says whether this
    box is about to name a member of staff.
    """
    from pipeline.__main__ import main

    path = os.path.join(EDGE_VISION, "pipeline", "config.example.yaml")
    import io
    import contextlib

    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = main(["check", "--config", path])
    out = buffer.getvalue()
    assert code == 0
    assert "till till-1" in out
    assert "retail footfall" in out
    assert "advisory" in out


def test_a_real_backend_still_refuses_a_retail_label_it_cannot_emit() -> None:
    """The safety this whole section rests on.

    The fakes carry the retail labels so a till can be commissioned; RF-DETR
    does not and must not, because it genuinely cannot find an item on a belt.
    A config that asks it to has to fail loudly at build, not run all day and
    report an honest-looking shop.
    """
    from models.rfdetr import RFDetrDetector

    assert "item" not in RFDetrDetector(variant="nano", weights=None).spec.labels

    config = CameraConfig.from_dict(
        camera_dict(till={"till_id": TILL, "points": [[160, 178], [160, 20]]})
    )
    rules = build_rules(config)
    with pytest.raises(ValueError, match=r"rules watch for \['item'\]"):
        CameraPipeline(
            CAMERA,
            detector=RFDetrDetector(variant="nano", weights=None),
            rules=rules,
            sink=MemorySink(),
            clock=ManualClock(wall_start=WALL),
        )


def test_the_fakes_carry_the_retail_labels_so_a_till_can_be_commissioned() -> None:
    from models.fake import COCO_FAKE_LABELS, FAKE_LABELS, RETAIL_FAKE_LABELS

    assert "item" in FAKE_LABELS
    assert set(RETAIL_FAKE_LABELS).isdisjoint(COCO_FAKE_LABELS)
    # And the COCO half still matches the real model exactly, which is what
    # makes a *house* config written against a fake valid against RF-DETR.
    from models.rfdetr import RFDETR_LABELS

    assert set(COCO_FAKE_LABELS) <= set(RFDETR_LABELS.values())


def test_every_registered_backend_can_be_built_from_a_config_stanza() -> None:
    """`backend: scripted` used to raise a TypeError from inside the registry.

    `DetectorConfig.build_kwargs()` passes a uniform set of keywords, so a
    backend that does not accept all of them cannot be named in a config file
    at all -- and the failure surfaces at commissioning, in a traceback through
    three modules, rather than as a message about the config.
    """
    from pipeline.config import DetectorConfig
    from models.registry import build_detector

    for backend in ("null", "scripted", "walker"):
        cfg = DetectorConfig(backend=backend)
        detector = build_detector(backend, **cfg.build_kwargs())
        detector.load()
        detector.close()
