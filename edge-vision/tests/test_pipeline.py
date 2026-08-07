"""The edge-vision pipeline, proved without a GPU, weights, ffmpeg or a network.

Every stage is exercised against deterministic inputs: a scripted detector
turns "a person walks up the drive and stands at the door for forty seconds"
into an exact sequence of boxes, so a dwell threshold can be tested from both
sides. A real model on real footage can only tell you the whole thing worked
once, on that clip, on that box.

What is *not* proved here, stated plainly rather than implied:

* No model accuracy figure and no benchmark. Weights cannot be downloaded in
  this environment and there is no GPU, so any latency or mAP number in this
  file would be fiction. `models/rfdetr.py` is importable and constructible;
  it has never been run against a real checkpoint here.
* No RTSP negotiation with a real camera. `RtspSource` is tested through an
  injected process factory: the argument list, the frame-boundary arithmetic,
  the reconnect backoff and the gap marking are real; whether a particular
  Hikvision speaks TCP RTSP is a site question.
* No ffmpeg encoding. `FfmpegClipWriter.command()` is asserted; the encode is
  not run, because ffmpeg is not installed here.

Run:
    PYTHONPATH=edge-vision python -m pytest edge-vision/tests/test_pipeline.py -q
"""

from __future__ import annotations

import ast
import io
import json
import os
import sys
import urllib.error
from typing import Dict, List, Optional, Sequence

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from models.base import (  # noqa: E402
    BaseDetector,
    Detector,
    DetectorSpec,
    DetectorUnavailable,
)
from models.fake import NullDetector, ScriptedDetector, WalkerDetector  # noqa: E402
from models.registry import build_detector, known_backends  # noqa: E402
from pipeline.build import build_camera, build_rules  # noqa: E402
from pipeline.clips import (  # noqa: E402
    ClipRecorder,
    FfmpegClipWriter,
    MemoryClipWriter,
    RingBuffer,
)
from pipeline.clock import ManualClock  # noqa: E402
from pipeline.config import CameraConfig, ConfigError, SiteConfig  # noqa: E402
from pipeline.events import (  # noqa: E402
    Event,
    EventKind,
    FanOutSink,
    HttpSink,
    JsonlSink,
    MemorySink,
)
from pipeline.geometry import Polygon, Segment, point_in_polygon  # noqa: E402
from pipeline.pipeline import CameraPipeline  # noqa: E402
from pipeline.rules import LineRule, RuleEngine, ZoneRule  # noqa: E402
from pipeline.source import ReplaySource, RtspSource  # noqa: E402
from pipeline.tracker import IoUTracker  # noqa: E402
from pipeline.types import BBox, Detection, Frame, PixelFormat, TrackState  # noqa: E402

EDGE_VISION = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CAMERA = "front-gate"
WIDTH, HEIGHT = 640, 360
FPS = 10.0


def frame(seq: int, *, ts: Optional[float] = None, gap: bool = False, data=b"") -> Frame:
    return Frame(
        camera_id=CAMERA,
        seq=seq,
        ts=seq / FPS if ts is None else ts,
        width=WIDTH,
        height=HEIGHT,
        pixel_format=PixelFormat.OPAQUE,
        data=data,
        gap_before=gap,
    )


def person(x: float, y: float, *, w: float = 40, h: float = 120, score: float = 0.9):
    """A person box whose *foot* is at (x, y) -- what zone rules test."""
    return Detection(label="person", score=score, box=BBox(x - w / 2, y - h, x + w / 2, y))


# The right-hand half of the frame: the driveway in the install survey.
DRIVEWAY = Polygon("driveway", [(320, 0), (640, 0), (640, 360), (320, 360)])
# A line across the middle, drawn top-to-bottom. Left of a top->bottom line in
# image coordinates (y down) is the +x side; the rule calls it "forward".
GATE_LINE = Segment("gate", (320, 0), (320, 360))


# ==========================================================================
# Geometry
# ==========================================================================


def test_point_in_polygon_basic_and_on_edge() -> None:
    square = [(0, 0), (10, 0), (10, 10), (0, 10)]
    assert point_in_polygon((5, 5), square)
    assert not point_in_polygon((15, 5), square)
    # On-edge counts as inside: zones are drawn on round pixel boundaries and
    # a subject walking the boundary would otherwise flicker in and out, which
    # is one notification per frame.
    assert point_in_polygon((0, 5), square)
    assert point_in_polygon((10, 10), square)


def test_concave_polygon_is_handled() -> None:
    # An L-shaped carport: the notch must not count as inside.
    shape = [(0, 0), (10, 0), (10, 4), (4, 4), (4, 10), (0, 10)]
    assert point_in_polygon((2, 2), shape)
    assert point_in_polygon((8, 2), shape)
    assert not point_in_polygon((8, 8), shape)


def test_polygon_needs_three_vertices() -> None:
    with pytest.raises(ValueError):
        Polygon("bad", [(0, 0), (1, 1)])


def test_line_crossing_direction_and_finite_extent() -> None:
    line = Segment("gate", (0, 0), (0, 10))
    assert line.crossed((-1, 5), (1, 5)) != 0
    assert line.crossed((1, 5), (-1, 5)) == -line.crossed((-1, 5), (1, 5))
    # Past the end of the segment: the infinite line was crossed, the gate was
    # not. Somebody walking round the far side of a driveway line has not
    # entered the driveway.
    assert line.crossed((-1, 50), (1, 50)) == 0
    # No crossing at all.
    assert line.crossed((1, 1), (2, 2)) == 0


def test_a_step_landing_exactly_on_the_line_defers_rather_than_double_counts() -> None:
    line = Segment("gate", (0, 0), (0, 10))
    assert line.crossed((-1, 5), (0, 5)) == 0
    assert line.crossed((0, 5), (1, 5)) == 0


# ==========================================================================
# Boxes
# ==========================================================================


def test_bbox_geometry() -> None:
    box = BBox(10, 20, 30, 60)
    assert box.width == 20 and box.height == 40 and box.area == 800
    assert box.centre == (20, 40)
    # The foot, not the centroid: on a wall-mounted camera a standing person's
    # centroid is a metre and a half above the ground the zone was drawn on.
    assert box.foot == (20, 60)


def test_bbox_iou_and_clipping() -> None:
    a = BBox(0, 0, 10, 10)
    assert a.iou(BBox(0, 0, 10, 10)) == 1.0
    assert a.iou(BBox(20, 20, 30, 30)) == 0.0
    assert a.iou(BBox(5, 0, 15, 10)) == pytest.approx(1 / 3)
    clipped = BBox(-5, -5, 700, 400).clip_to(WIDTH, HEIGHT)
    assert clipped.as_tuple() == (0.0, 0.0, float(WIDTH), float(HEIGHT))


def test_degenerate_box_is_refused_at_construction() -> None:
    with pytest.raises(ValueError):
        BBox(10, 0, 0, 10)


def test_detection_refuses_an_impossible_score() -> None:
    with pytest.raises(ValueError):
        Detection(label="person", score=1.4, box=BBox(0, 0, 1, 1))


# ==========================================================================
# The detector interface
# ==========================================================================


def test_detector_filters_by_score_and_label_and_clips_boxes() -> None:
    script = {
        1: [
            Detection("person", 0.9, BBox(-20, 0, 40, 200)),
            Detection("person", 0.2, BBox(100, 100, 140, 200)),
            Detection("car", 0.95, BBox(200, 100, 300, 200)),
        ]
    }
    detector = ScriptedDetector(script, score_threshold=0.5, labels=["person"])
    detector.load()
    out = detector.detect(frame(1))
    assert len(out) == 1
    assert out[0].label == "person"
    assert out[0].box.x1 == 0.0  # clipped into the frame


def test_detector_refuses_use_before_load() -> None:
    detector = ScriptedDetector({})
    with pytest.raises(DetectorUnavailable):
        detector.detect(frame(1))


def test_detector_refuses_a_pixel_format_it_did_not_declare() -> None:
    spec = DetectorSpec(
        name="rgb-only", licence="Apache-2.0", labels=("person",),
        accepts=(PixelFormat.RGB24,),
    )

    class RgbOnly(BaseDetector):
        def _raw_detect(self, f: Frame) -> Sequence[Detection]:
            return ()

    detector = RgbOnly(spec)
    detector.load()
    with pytest.raises(ValueError, match="accepts"):
        detector.detect(frame(1))


def test_detector_refuses_labels_it_cannot_emit() -> None:
    with pytest.raises(ValueError, match="cannot emit"):
        ScriptedDetector({}, labels=["elephant"])


def test_detections_come_back_sorted_and_capped() -> None:
    script = {
        1: [
            Detection("person", 0.5, BBox(0, 0, 10, 10)),
            Detection("person", 0.99, BBox(20, 0, 30, 10)),
            Detection("person", 0.7, BBox(40, 0, 50, 10)),
        ]
    }
    detector = ScriptedDetector(script, score_threshold=0.0)
    detector.load()
    detector.max_detections = 2
    out = detector.detect(frame(1))
    assert [round(d.score, 2) for d in out] == [0.99, 0.7]


def test_scripted_detector_is_deterministic_even_with_jitter() -> None:
    script = {i: [person(100 + i, 300)] for i in range(1, 6)}
    runs = []
    for _ in range(2):
        detector = ScriptedDetector(script, jitter=3.0, seed=7)
        detector.load()
        runs.append([detector.detect(frame(i))[0].box.as_tuple() for i in range(1, 6)])
    assert runs[0] == runs[1]
    assert runs[0][0] != script[1][0].box.as_tuple()  # jitter really applied


def test_registry_builds_by_name_and_names_the_alternatives() -> None:
    detector = build_detector("null")
    assert detector.spec.name == "null"
    with pytest.raises(ValueError, match="unknown detector backend"):
        build_detector("yolo-whatever")
    assert "rfdetr-nano" in known_backends()


def test_rfdetr_is_importable_but_not_required() -> None:
    """The production path must load in an environment that cannot run it.

    Constructing it states the licence, the labels and the input size -- enough
    to validate a config on a laptop. Loading it here fails with a message that
    names what is missing, which is the whole design: no weights, no network,
    no silent fallback to a model nobody chose.
    """
    from models.rfdetr import RFDetrDetector

    detector = RFDetrDetector(variant="nano", weights=None)
    assert detector.spec.licence == "Apache-2.0"
    assert "person" in detector.spec.labels
    with pytest.raises(DetectorUnavailable) as excinfo:
        detector.load()
    assert "checkpoint" in str(excinfo.value)


# ==========================================================================
# Tracking
# ==========================================================================


def make_tracker(**kw) -> IoUTracker:
    kw.setdefault("min_hits", 3)
    return IoUTracker(**kw)


def test_a_walking_subject_keeps_one_identity() -> None:
    tracker = make_tracker()
    ids = set()
    for i in range(20):
        update = tracker.update(CAMERA, [person(100 + i * 8, 300)], i / FPS)
        ids.update(t.track_id for t in update.active)
    assert ids == {1}, "a person moving 8 px per frame must not be re-identified"


def test_a_track_is_tentative_until_min_hits() -> None:
    tracker = make_tracker(min_hits=3)
    for i in range(2):
        update = tracker.update(CAMERA, [person(100, 300)], i / FPS)
        assert update.confirmed == []
    update = tracker.update(CAMERA, [person(100, 300)], 0.2)
    assert [t.state for t in update.active] == [TrackState.CONFIRMED]


def test_a_car_and_a_person_overlapping_do_not_swap_identity() -> None:
    tracker = make_tracker(min_hits=1)
    car = Detection("car", 0.9, BBox(100, 100, 300, 300))
    ped = Detection("person", 0.9, BBox(120, 180, 160, 300))
    for i in range(4):
        update = tracker.update(CAMERA, [car, ped], i / FPS)
    labels = {t.track_id: t.label for t in update.active}
    assert sorted(labels.values()) == ["car", "person"]
    assert len(labels) == 2


def test_a_track_coasts_then_ends_after_max_age() -> None:
    tracker = make_tracker(min_hits=1, max_age_s=0.5)
    tracker.update(CAMERA, [person(100, 300)], 0.0)
    update = tracker.update(CAMERA, [], 0.2)
    assert update.active[0].state is TrackState.COASTING
    assert update.ended == []
    update = tracker.update(CAMERA, [], 0.8)
    assert [t.track_id for t in update.ended] == [1]
    assert update.active == []


def test_reset_drops_everything_after_a_stream_gap() -> None:
    """A dwell timer must never count time nobody could see.

    After a reconnect of unknown length the subject may have left and been
    replaced. Bridging the gap would let "someone stood at the door for two
    minutes" be produced by two different people and ninety seconds of dead
    stream.
    """
    tracker = make_tracker(min_hits=1)
    tracker.update(CAMERA, [person(100, 300)], 0.0)
    dropped = tracker.reset()
    assert [t.track_id for t in dropped] == [1]
    update = tracker.update(CAMERA, [person(100, 300)], 30.0)
    assert update.active[0].track_id == 2


def test_track_count_is_capped() -> None:
    tracker = make_tracker(min_hits=1, max_tracks=3)
    dets = [person(50 * i, 300) for i in range(1, 9)]
    update = tracker.update(CAMERA, dets, 0.0)
    assert len(update.active) == 3


def test_jittery_detections_still_hold_one_identity() -> None:
    tracker = make_tracker(min_hits=2)
    script = {i: [person(100 + i * 5, 300)] for i in range(1, 30)}
    detector = ScriptedDetector(script, jitter=6.0, seed=3)
    detector.load()
    ids = set()
    for i in range(1, 30):
        update = tracker.update(CAMERA, detector.detect(frame(i)), i / FPS)
        ids.update(t.track_id for t in update.active)
    assert ids == {1}


# ==========================================================================
# Rules
# ==========================================================================


def run_rule(rule, tracker: IoUTracker, detections_by_time) -> List[Event]:
    events: List[Event] = []
    for ts, dets in detections_by_time:
        update = tracker.update(CAMERA, dets, ts)
        events.extend(rule.evaluate(CAMERA, update, wall_ts=1_760_000_000 + ts))
    return events


def test_zone_entry_fires_once_per_visit() -> None:
    rule = ZoneRule("front.driveway", DRIVEWAY, cooldown_s=0.0)
    tracker = make_tracker(min_hits=1)
    timeline = [(i / FPS, [person(400, 300)]) for i in range(10)]
    events = run_rule(rule, tracker, timeline)
    assert [e.kind for e in events] == [EventKind.ZONE_ENTERED]
    assert events[0].zone == "driveway"
    assert events[0].track_id == 1


def walk(xs: Sequence[float], *, start_ts: float = 0.0, y: float = 300.0):
    """A timeline of one person at successive foot positions, 10 fps."""
    return [(start_ts + i / FPS, [person(x, y)]) for i, x in enumerate(xs)]


def test_leaving_and_returning_is_a_second_visit() -> None:
    rule = ZoneRule("front.driveway", DRIVEWAY, cooldown_s=0.0, emit_exit=True)
    tracker = make_tracker(min_hits=1)
    # One continuous walk: in at 400, out to 100, back in. Steps of 20 px keep
    # the IoU association alive, so this is one subject making two visits and
    # not three subjects appearing out of nowhere.
    xs = list(range(400, 80, -20)) + list(range(100, 420, 20))
    kinds = [e.kind for e in run_rule(rule, tracker, walk(xs))]
    assert kinds == [
        EventKind.ZONE_ENTERED,
        EventKind.ZONE_EXITED,
        EventKind.ZONE_ENTERED,
    ]


def test_dwell_fires_once_after_the_threshold_and_not_before() -> None:
    rule = ZoneRule(
        "front.doorstep", DRIVEWAY, dwell_s=3.0, cooldown_s=0.0, emit_enter=False
    )
    tracker = make_tracker(min_hits=1)
    timeline = [(i * 0.5, [person(400, 300)]) for i in range(20)]  # 10 s
    events = run_rule(rule, tracker, timeline)
    assert [e.kind for e in events] == [EventKind.ZONE_DWELL]
    assert events[0].ts == pytest.approx(3.0)
    assert events[0].dwell_s == pytest.approx(3.0)


def test_a_dwell_shorter_than_the_threshold_says_nothing() -> None:
    rule = ZoneRule(
        "front.doorstep", DRIVEWAY, dwell_s=30.0, cooldown_s=0.0, emit_enter=False
    )
    tracker = make_tracker(min_hits=1)
    timeline = [(i * 0.5, [person(400, 300)]) for i in range(20)]  # 10 s
    assert run_rule(rule, tracker, timeline) == []


def test_a_track_that_vanishes_does_not_keep_dwelling() -> None:
    """The occlusion case. The subject is gone; the timer goes with them."""
    rule = ZoneRule(
        "front.doorstep", DRIVEWAY, dwell_s=3.0, cooldown_s=0.0, emit_enter=False
    )
    tracker = make_tracker(min_hits=1, max_age_s=0.3)
    timeline = (
        [(i * 0.5, [person(400, 300)]) for i in range(4)]  # 0.0 - 1.5 s inside
        + [(2.0 + i * 0.5, []) for i in range(4)]  # gone
        + [(4.0 + i * 0.5, [person(400, 300)]) for i in range(4)]  # back
    )
    events = run_rule(rule, tracker, timeline)
    assert events == [], "dwell must not accumulate across an absence"


def test_the_cooldown_caps_repeats_but_not_across_kinds() -> None:
    rule = ZoneRule("front.driveway", DRIVEWAY, dwell_s=1.0, cooldown_s=60.0)
    tracker = make_tracker(min_hits=1)
    timeline = [(i * 0.5, [person(400, 300)]) for i in range(10)]
    kinds = [e.kind for e in run_rule(rule, tracker, timeline)]
    # The dwell is not swallowed by the entry's cooldown: they are different
    # things to tell somebody about.
    assert kinds == [EventKind.ZONE_ENTERED, EventKind.ZONE_DWELL]


def test_a_second_subject_within_the_cooldown_is_suppressed() -> None:
    rule = ZoneRule("front.driveway", DRIVEWAY, cooldown_s=60.0)
    tracker = make_tracker(min_hits=1)
    timeline = [
        (0.0, [person(400, 300)]),
        (0.1, [person(400, 300)]),
        (0.2, [person(400, 300), person(500, 300)]),
        (0.3, [person(400, 300), person(500, 300)]),
    ]
    events = run_rule(rule, tracker, timeline)
    assert len(events) == 1
    assert rule.suppressed == 1


def test_zone_membership_uses_the_foot_not_the_centroid() -> None:
    """A tall subject whose feet are outside the zone is outside the zone."""
    zone = Polygon("strip", [(0, 300), (640, 300), (640, 360), (0, 360)])
    rule = ZoneRule("front.strip", zone, cooldown_s=0.0)
    tracker = make_tracker(min_hits=1)
    # Centroid at y=250 (outside), foot at y=310 (inside).
    inside = Detection("person", 0.9, BBox(100, 190, 140, 310))
    events = run_rule(rule, tracker, [(0.0, [inside])])
    assert [e.kind for e in events] == [EventKind.ZONE_ENTERED]

    # And the converse: standing on a balcony above the strip.
    tracker2 = make_tracker(min_hits=1)
    rule2 = ZoneRule("front.strip2", zone, cooldown_s=0.0)
    above = Detection("person", 0.9, BBox(100, 100, 140, 290))
    assert run_rule(rule2, tracker2, [(0.0, [above])]) == []


def test_line_crossing_reports_a_direction() -> None:
    rule = LineRule("front.gate", GATE_LINE, cooldown_s=0.0)
    tracker = make_tracker(min_hits=1)
    events = run_rule(rule, tracker, walk(range(200, 460, 20)))
    assert len(events) == 1
    assert events[0].kind is EventKind.LINE_CROSSED
    assert events[0].direction in ("forward", "reverse")
    outward = events[0].direction

    tracker = make_tracker(min_hits=1)
    rule = LineRule("front.gate", GATE_LINE, cooldown_s=0.0)
    events = run_rule(rule, tracker, walk(range(440, 180, -20)))
    assert len(events) == 1
    assert events[0].direction != outward


def test_a_direction_filtered_line_ignores_the_other_way() -> None:
    tracker = make_tracker(min_hits=1)
    probe = LineRule("probe", GATE_LINE, cooldown_s=0.0)
    inbound = walk(range(200, 460, 20))
    wanted = run_rule(probe, tracker, inbound)[0].direction
    unwanted = "reverse" if wanted == "forward" else "forward"

    rule = LineRule("front.gate", GATE_LINE, direction=unwanted, cooldown_s=0.0)
    tracker = make_tracker(min_hits=1)
    assert run_rule(rule, tracker, inbound) == []


def test_line_rule_rejects_a_nonsense_direction() -> None:
    with pytest.raises(ValueError, match="direction"):
        LineRule("front.gate", GATE_LINE, direction="northwards")


def test_rule_engine_refuses_duplicate_ids() -> None:
    with pytest.raises(ValueError, match="duplicate rule ids"):
        RuleEngine([ZoneRule("a", DRIVEWAY), ZoneRule("a", DRIVEWAY)])


def test_rules_do_not_mutate_tracks() -> None:
    rule = ZoneRule("front.driveway", DRIVEWAY, cooldown_s=0.0)
    tracker = make_tracker(min_hits=1)
    update = tracker.update(CAMERA, [person(400, 300)], 0.0)
    before = [(t.track_id, t.box.as_tuple(), t.hits, t.state) for t in update.active]
    rule.evaluate(CAMERA, update, wall_ts=0.0)
    after = [(t.track_id, t.box.as_tuple(), t.hits, t.state) for t in update.active]
    assert before == after


# ==========================================================================
# Events and sinks
# ==========================================================================


def sample_event(**kw) -> Event:
    base = dict(
        kind=EventKind.ZONE_ENTERED,
        camera_id=CAMERA,
        ts=12.5,
        wall_ts=1_760_000_000.0,
        rule_id="front.driveway",
        track_id=3,
        label="person",
        score=0.91,
        box=BBox(10, 20, 50, 140),
        zone="driveway",
    )
    base.update(kw)
    return Event(**base)


def test_an_event_carries_no_pixels() -> None:
    """The architectural promise for Phase 6: frames never leave the box.

    If somebody adds a thumbnail "just for the notification", this fails --
    which is the point of asserting it here rather than writing it in a doc.
    """
    payload = sample_event().to_dict()
    serialised = json.dumps(payload)  # bytes would raise here
    assert "data" not in payload and "frame" not in payload
    for value in payload.values():
        assert not isinstance(value, (bytes, bytearray))
    assert len(serialised) < 1024


def test_event_ids_are_deterministic_and_distinguishing() -> None:
    assert sample_event().event_id == sample_event().event_id
    assert sample_event().event_id != sample_event(track_id=4).event_id
    assert sample_event().event_id != sample_event(ts=12.6).event_id


def test_jsonl_sink_round_trips(tmp_path) -> None:
    path = str(tmp_path / "sub" / "events.jsonl")
    sink = JsonlSink(path)
    sink.emit(sample_event())
    sink.emit(sample_event(kind=EventKind.ZONE_DWELL, dwell_s=41.0))
    sink.close()
    rows = [json.loads(line) for line in open(path, encoding="utf-8")]
    assert [r["kind"] for r in rows] == ["zone_entered", "zone_dwell"]
    assert rows[1]["dwell_s"] == 41.0


def test_http_sink_counts_failures_instead_of_raising() -> None:
    """A hub that is down must not stop a camera from watching a house."""
    sent = []

    def ok(request, timeout=None):
        sent.append(request)
        return io.BytesIO(b"")

    def broken(request, timeout=None):
        raise urllib.error.URLError("hub is rebooting")

    sink = HttpSink("http://hub:8123/api/veyviz/vision", token="t", opener=ok)
    sink.emit(sample_event())
    assert sink.delivered == 1
    assert sent[0].get_header("Authorization") == "Bearer t"
    assert json.loads(sent[0].data)["kind"] == "zone_entered"

    sink = HttpSink("http://hub:8123/api/veyviz/vision", opener=broken)
    sink.emit(sample_event())
    assert (sink.delivered, sink.failed) == (0, 1)
    assert "URLError" in sink.last_error


def test_fanout_continues_past_a_broken_sink() -> None:
    class Broken:
        def emit(self, event):
            raise RuntimeError("disk full")

        def close(self):
            pass

    good = MemorySink()
    fan = FanOutSink(Broken(), good)
    fan.emit(sample_event())
    assert len(good.events) == 1
    assert fan.errors and "disk full" in fan.errors[0]


# ==========================================================================
# Clips
# ==========================================================================


def test_ring_buffer_evicts_by_age() -> None:
    buffer = RingBuffer(seconds=1.0, max_frames=1000)
    for i in range(30):
        buffer.append(frame(i))
    assert len(buffer) == 11  # 1.0 s at 10 fps, inclusive of the current frame
    assert buffer.evicted_early == 0


def test_ring_buffer_evicts_early_when_bytes_bind_and_says_so() -> None:
    """A 10 s pre-roll at 1080p is 600 MB. The box has 4 GB. It must not try."""
    buffer = RingBuffer(seconds=10.0, max_frames=1000, max_bytes=1000)
    for i in range(20):
        buffer.append(frame(i, data=b"x" * 200))
    assert buffer.nbytes <= 1000 + 200
    assert buffer.evicted_early > 0


def test_a_clip_starts_before_the_event() -> None:
    """Pre-roll is the whole value of the clip.

    Footage that begins when the rule fired shows a person already at the door
    and answers nothing about how they got there.
    """
    writer = MemoryClipWriter()
    recorder = ClipRecorder(writer, pre_roll_s=1.0, post_roll_s=1.0)
    for i in range(20):
        recorder.observe(frame(i))
        if i == 15:
            recorder.trigger("clip1", CAMERA, frame(i).ts)
    result = None
    for i in range(20, 40):
        result = recorder.observe(frame(i))
        if result:
            break
    assert result is not None
    assert result.start_ts == pytest.approx(0.5)  # 1 s before the trigger at 1.5
    assert result.end_ts == pytest.approx(2.5)
    assert result.frames == 21
    assert writer.written[0]["clip_id"] == "clip1"


def test_a_second_trigger_extends_the_clip_rather_than_starting_another() -> None:
    """Otherwise a customer gets 30 GB of near-identical overlapping clips."""
    writer = MemoryClipWriter()
    recorder = ClipRecorder(writer, pre_roll_s=0.5, post_roll_s=1.0)
    for i in range(10):
        recorder.observe(frame(i))
    first = recorder.trigger("clipA", CAMERA, 1.0)
    second = recorder.trigger("clipB", CAMERA, 1.5)
    assert first == second == "clipA"
    result = None
    for i in range(10, 60):
        result = recorder.observe(frame(i))
        if result:
            break
    assert result is not None and result.clip_id == "clipA"
    assert result.end_ts == pytest.approx(2.5)  # extended by the second trigger
    assert len(writer.written) == 1


def test_a_clip_is_capped_in_length() -> None:
    writer = MemoryClipWriter()
    recorder = ClipRecorder(writer, pre_roll_s=0.0, post_roll_s=5.0, max_clip_s=2.0)
    recorder.observe(frame(0))
    recorder.trigger("clip", CAMERA, 0.0)
    result = None
    for i in range(1, 100):
        result = recorder.observe(frame(i))
        if result:
            break
        recorder.trigger("clip", CAMERA, i / FPS)  # continuously re-triggered
    assert result is not None
    assert result.duration == pytest.approx(2.0, abs=0.1)


def test_flush_saves_an_in_flight_clip() -> None:
    writer = MemoryClipWriter()
    recorder = ClipRecorder(writer, pre_roll_s=0.5, post_roll_s=30.0)
    for i in range(10):
        recorder.observe(frame(i))
    recorder.trigger("clip", CAMERA, 0.9)
    for i in range(10, 15):
        recorder.observe(frame(i))
    result = recorder.flush(ts=1.4)
    assert result is not None and result.frames > 0
    assert len(writer.written) == 1


def test_ffmpeg_clip_command_is_the_one_we_mean(tmp_path) -> None:
    """A wrong -pix_fmt produces green video nobody notices until a customer
    asks for footage, so the argument list is asserted rather than trusted."""
    writer = FfmpegClipWriter(str(tmp_path), fps=10, encoder="h264_rkmpp")
    cmd = writer.command(str(tmp_path / "a.mp4"), 640, 360, "rgb24")
    assert cmd[0] == "ffmpeg"
    assert "-f" in cmd and "rawvideo" in cmd
    assert cmd[cmd.index("-s") + 1] == "640x360"
    assert cmd[cmd.index("-pix_fmt") + 1] == "rgb24"  # input format
    assert cmd[cmd.index("-c:v") + 1] == "h264_rkmpp"
    assert cmd[-1].endswith("a.mp4")
    assert "yuv420p" in cmd  # output must be playable on a phone


def test_ffmpeg_writer_pipes_every_frame(tmp_path) -> None:
    class FakeProc:
        def __init__(self):
            self.stdin = io.BytesIO()
            self.waited = False

        def wait(self):
            self.waited = True
            return 0

    procs = []

    def spawn(cmd, **kw):
        proc = FakeProc()
        proc.stdin.close = lambda: None  # keep the buffer readable after write
        procs.append(proc)
        return proc

    writer = FfmpegClipWriter(str(tmp_path), spawn=spawn)
    frames = [frame(i, data=b"ab" * 3) for i in range(5)]
    path = writer.write("clip1", CAMERA, frames)
    assert path.endswith(f"{CAMERA}-clip1.mp4")
    assert procs[0].stdin.getvalue() == b"ab" * 3 * 5
    assert procs[0].waited


# ==========================================================================
# Sources
# ==========================================================================


class FakeProcess:
    def __init__(self, payload: bytes):
        self.stdout = io.BytesIO(payload)
        self.stderr = io.BytesIO(b"")
        self.terminated = False

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0


def test_rtsp_command_forces_the_geometry_we_validate_zones_against() -> None:
    source = RtspSource(
        CAMERA, "rtsp://cam/stream1", width=640, height=360, fps=10,
        transport="tcp", hwaccel="rkmpp",
    )
    cmd = source.command()
    assert cmd[cmd.index("-rtsp_transport") + 1] == "tcp"
    assert cmd[cmd.index("-hwaccel") + 1] == "rkmpp"
    assert cmd[cmd.index("-vf") + 1] == "scale=640:360,fps=10"
    assert cmd[cmd.index("-pix_fmt") + 1] == "rgb24"
    assert cmd[-1] == "-"
    assert source.frame_bytes == 640 * 360 * 3


def test_rtsp_source_splits_the_pipe_into_whole_frames() -> None:
    clock = ManualClock()
    width, height = 4, 2
    size = width * height * 3
    payload = b"".join(bytes([i]) * size for i in range(3))
    procs = []

    def spawn(cmd, **kw):
        proc = FakeProcess(payload if not procs else b"")
        procs.append(proc)
        return proc

    source = RtspSource(
        CAMERA, "rtsp://cam", width=width, height=height, fps=5,
        clock=clock, spawn=spawn, max_reconnects=0,
    )
    frames = list(source.frames())
    assert [f.seq for f in frames] == [1, 2, 3]
    assert {len(f.data) for f in frames} == {size}
    assert frames[0].data[0] == 0 and frames[2].data[0] == 2
    assert source.stats.frames == 3


def test_a_torn_final_frame_is_discarded_not_decoded() -> None:
    clock = ManualClock()
    size = 4 * 2 * 3
    payload = b"\x01" * size + b"\x02" * (size - 5)  # one whole frame, one torn

    def spawn(cmd, **kw):
        return FakeProcess(payload)

    source = RtspSource(
        CAMERA, "rtsp://cam", width=4, height=2, clock=clock,
        spawn=spawn, max_reconnects=0,
    )
    frames = list(source.frames())
    assert len(frames) == 1
    assert source.stats.short_reads == 1


def test_a_dropped_stream_reconnects_with_backoff_and_marks_the_gap() -> None:
    """A camera rebooting is Tuesday, not an error. But the next frame is not
    continuous with the last one, and the tracker has to be told.

    Also pins the backoff's two halves: it escalates while the camera stays
    down, and it *resets* once a stream delivers a frame -- otherwise a camera
    that drops once an hour ends up on a thirty-second reconnect forever.
    """
    clock = ManualClock()
    size = 4 * 2 * 3
    payloads = [b"\x01" * size, b"", b"", b"\x04" * size]
    spawned = []

    def spawn(cmd, **kw):
        index = len(spawned)
        spawned.append(cmd)
        return FakeProcess(payloads[index] if index < len(payloads) else b"")

    source = RtspSource(
        CAMERA, "rtsp://cam", width=4, height=2, clock=clock, spawn=spawn,
        backoff_s=(1.0, 2.0, 5.0), max_reconnects=5,
    )
    frames = list(source.frames())
    assert [f.gap_before for f in frames] == [False, True]
    # Six stream ends: five retried, the sixth hit the lifetime cap.
    assert source.stats.reconnects == 6
    # 1, 2, 5 while it stays down; back to 1 after the frame at attempt four.
    assert clock.sleeps == [1.0, 2.0, 5.0, 1.0, 2.0]


def test_a_source_that_cannot_be_spawned_gives_up_rather_than_spinning() -> None:
    clock = ManualClock()

    def spawn(cmd, **kw):
        raise OSError("ffmpeg: not found")

    source = RtspSource(
        CAMERA, "rtsp://cam", width=4, height=2, clock=clock, spawn=spawn,
        backoff_s=(0.5,), max_reconnects=2,
    )
    assert list(source.frames()) == []
    assert source.stats.spawn_failures == 3


def test_stop_after_bounds_a_commissioning_capture() -> None:
    size = 4 * 2 * 3

    def spawn(cmd, **kw):
        return FakeProcess(b"\x07" * size * 100)

    source = RtspSource(
        CAMERA, "rtsp://cam", width=4, height=2, clock=ManualClock(),
        spawn=spawn, stop_after=5,
    )
    assert len(list(source.frames())) == 5


# ==========================================================================
# The whole pipeline
# ==========================================================================


def build_pipeline(
    detector: Detector,
    rules,
    *,
    recorder: Optional[ClipRecorder] = None,
    detect_every: int = 1,
    tracker: Optional[IoUTracker] = None,
) -> tuple:
    sink = MemorySink()
    pipeline = CameraPipeline(
        CAMERA,
        detector=detector,
        rules=rules,
        sink=sink,
        recorder=recorder,
        tracker=tracker or make_tracker(min_hits=2),
        clock=ManualClock(),
        detect_every=detect_every,
    )
    pipeline.start()
    return pipeline, sink


def test_end_to_end_a_visitor_at_the_door_produces_an_event_and_a_clip() -> None:
    """The whole product, in one test, with no model and no camera.

    A person walks into the driveway at t=1 s and stays. The pipeline must:
    confirm the track, raise ZONE_ENTERED, raise ZONE_DWELL after 5 s, attach a
    clip id to both, and finish a clip whose footage starts before the entry.
    """
    script: Dict[int, List[Detection]] = {}
    for seq in range(1, 201):
        ts = seq / FPS
        if ts >= 5.0:  # nobody there for the first five seconds
            script[seq] = [person(420, 300)]
    detector = ScriptedDetector(script, score_threshold=0.0)
    rule = ZoneRule("front.driveway", DRIVEWAY, dwell_s=5.0, cooldown_s=0.0)
    writer = MemoryClipWriter()
    recorder = ClipRecorder(writer, pre_roll_s=2.0, post_roll_s=2.0, max_frames=100)
    pipeline, sink = build_pipeline(detector, [rule], recorder=recorder)

    for seq in range(1, 201):
        pipeline.process(frame(seq))
    pipeline.stop()

    entered = sink.of_kind(EventKind.ZONE_ENTERED)
    dwelled = sink.of_kind(EventKind.ZONE_DWELL)
    clips = sink.of_kind(EventKind.CLIP_READY)
    assert len(entered) == 1 and len(dwelled) == 1
    assert entered[0].ts == pytest.approx(5.1, abs=0.05)  # confirmed on hit 2
    assert dwelled[0].ts == pytest.approx(10.1, abs=0.05)
    assert entered[0].clip_id and dwelled[0].clip_id
    assert entered[0].clip_id != dwelled[0].clip_id  # separate incidents
    assert len(clips) == 2

    first_clip = writer.written[0]["frames"]
    assert first_clip[0].ts < entered[0].ts, "the clip must start before the event"
    assert first_clip[0].ts == pytest.approx(entered[0].ts - 2.0, abs=0.15)
    assert pipeline.stats.frames == 200
    assert pipeline.stats.inferences == 200


def test_nothing_is_reported_when_nothing_is_detected() -> None:
    """The control case: events must come from detections, not from plumbing."""
    pipeline, sink = build_pipeline(
        NullDetector(), [ZoneRule("front.driveway", DRIVEWAY, cooldown_s=0.0)]
    )
    for seq in range(1, 100):
        pipeline.process(frame(seq))
    pipeline.stop()
    assert sink.events == []


def test_detect_every_skips_inference_but_not_the_clip_buffer() -> None:
    """The RK3588 compute budget: four cameras cannot each run 10 fps of DETR.

    Inference drops to every other frame; the ring buffer still sees them all,
    so clips stay smooth at the full frame rate.
    """
    script = {seq: [person(420, 300)] for seq in range(1, 41)}
    detector = ScriptedDetector(script, score_threshold=0.0)
    recorder = ClipRecorder(MemoryClipWriter(), pre_roll_s=10.0, post_roll_s=1.0)
    pipeline, _ = build_pipeline(
        detector, [ZoneRule("z", DRIVEWAY, cooldown_s=0.0)],
        recorder=recorder, detect_every=2,
    )
    for seq in range(1, 41):
        pipeline.process(frame(seq))
    assert pipeline.stats.inferences == 20
    assert detector.calls == 20
    assert len(recorder.buffer) == 40


def test_a_stream_gap_resets_tracking_and_is_reported() -> None:
    script = {seq: [person(420, 300)] for seq in range(1, 41)}
    detector = ScriptedDetector(script, score_threshold=0.0)
    rule = ZoneRule("front.driveway", DRIVEWAY, cooldown_s=0.0)
    pipeline, sink = build_pipeline(detector, [rule])
    for seq in range(1, 11):
        pipeline.process(frame(seq))
    pipeline.process(frame(11, ts=300.0, gap=True))
    for seq in range(12, 20):
        pipeline.process(frame(seq, ts=300.0 + seq / FPS))

    status = sink.of_kind(EventKind.PIPELINE_STATUS)
    assert len(status) == 1 and status[0].detail["stream_gap"] is True
    entered = sink.of_kind(EventKind.ZONE_ENTERED)
    # Two visits: the pipeline does not claim the person it sees after a
    # five-minute gap is the person it saw before it.
    assert len(entered) == 2
    assert entered[0].track_id != entered[1].track_id


def test_a_truncated_pre_roll_is_reported_once() -> None:
    script = {seq: [person(420, 300)] for seq in range(1, 61)}
    recorder = ClipRecorder(
        MemoryClipWriter(), pre_roll_s=30.0, post_roll_s=1.0, max_frames=5
    )
    pipeline, sink = build_pipeline(
        ScriptedDetector(script, score_threshold=0.0),
        [ZoneRule("z", DRIVEWAY, cooldown_s=0.0)],
        recorder=recorder,
    )
    for seq in range(1, 61):
        pipeline.process(frame(seq, data=b"x" * 16))
    truncation = [
        e
        for e in sink.of_kind(EventKind.PIPELINE_STATUS)
        if e.detail.get("pre_roll_truncated")
    ]
    assert len(truncation) == 1, "reported once, not every frame"


def test_a_rule_watching_for_a_label_the_model_cannot_emit_fails_at_build() -> None:
    """Otherwise the rule is silently dead and looks exactly like a camera fault."""
    with pytest.raises(ValueError, match="rules watch for"):
        CameraPipeline(
            CAMERA,
            detector=NullDetector(),
            rules=[ZoneRule("z", DRIVEWAY, labels=["lorry"])],
            clock=ManualClock(),
        )


def test_process_before_start_is_refused() -> None:
    pipeline = CameraPipeline(
        CAMERA, detector=NullDetector(), rules=[ZoneRule("z", DRIVEWAY)],
        clock=ManualClock(),
    )
    with pytest.raises(DetectorUnavailable):
        pipeline.process(frame(1))


def test_a_frame_from_the_wrong_camera_is_refused() -> None:
    pipeline, _ = build_pipeline(NullDetector(), [ZoneRule("z", DRIVEWAY)])
    other = Frame(camera_id="back-door", seq=1, ts=0.0, width=WIDTH, height=HEIGHT)
    with pytest.raises(ValueError, match="wrong|back-door"):
        pipeline.process(other)


def test_run_consumes_a_source_and_shuts_down_cleanly() -> None:
    frames = [frame(seq) for seq in range(1, 61)]
    script = {seq: [person(420, 300)] for seq in range(1, 61)}
    recorder = ClipRecorder(MemoryClipWriter(), pre_roll_s=1.0, post_roll_s=30.0)
    pipeline, sink = build_pipeline(
        ScriptedDetector(script, score_threshold=0.0),
        [ZoneRule("z", DRIVEWAY, cooldown_s=0.0)],
        recorder=recorder,
    )
    source = ReplaySource(CAMERA, frames)
    stats = pipeline.run(source)
    assert stats.frames == 60
    assert source.closed
    # The post-roll never elapsed, but the footage of what did happen is still
    # written: an incident that ends with the box being switched off is exactly
    # the one somebody wants.
    assert sink.of_kind(EventKind.CLIP_READY)


def test_walker_detector_drives_a_line_crossing_end_to_end() -> None:
    detector = WalkerDetector(start=(100.0, 300.0), velocity=(120.0, 0.0))
    rule = LineRule("front.gate", GATE_LINE, cooldown_s=0.0)
    pipeline, sink = build_pipeline(detector, [rule])
    for seq in range(1, 61):
        pipeline.process(frame(seq))
    crossings = sink.of_kind(EventKind.LINE_CROSSED)
    assert len(crossings) == 1
    assert crossings[0].ts == pytest.approx((320 - 100) / 120.0, abs=0.2)


# ==========================================================================
# Configuration
# ==========================================================================


def valid_camera_dict(**overrides) -> dict:
    base = {
        "camera_id": "front-gate",
        "source": {"url": "rtsp://cam/stream1", "width": 640, "height": 360},
        "detector": {"backend": "null"},
        "zones": [
            {
                "name": "driveway",
                "points": [[320, 0], [640, 0], [640, 360], [320, 360]],
                "dwell_s": 20,
            }
        ],
    }
    base.update(overrides)
    return base


def test_a_valid_camera_config_builds() -> None:
    config = CameraConfig.from_dict(valid_camera_dict())
    assert config.camera_id == "front-gate"
    assert config.zones[0].dwell_s == 20
    assert [p.name for p in config.polygons()] == ["driveway"]
    rules = build_rules(config)
    assert rules[0].rule_id == "front-gate.driveway"


def test_a_zone_outside_the_scaled_frame_is_refused_with_the_reason() -> None:
    """The most common install mistake: zones drawn on a 1080p snapshot.

    Its symptom -- a rule that never fires -- is indistinguishable from a
    camera fault, so it has to fail at startup with the actual numbers.
    """
    bad = valid_camera_dict(
        zones=[
            {
                "name": "driveway",
                "points": [[960, 0], [1920, 0], [1920, 1080], [960, 1080]],
            }
        ]
    )
    with pytest.raises(ConfigError, match="outside the 640x360 frame"):
        CameraConfig.from_dict(bad)


def test_an_unknown_key_is_an_error_not_a_shrug() -> None:
    with pytest.raises(ConfigError, match="unknown key"):
        CameraConfig.from_dict(valid_camera_dict(detector={"backend": "null", "fps": 5}))


def test_a_camera_with_no_rules_is_refused() -> None:
    """A camera that watches nothing. Now four ways of watching, not two."""
    with pytest.raises(ConfigError, match="no zones, no lines, no till"):
        CameraConfig.from_dict(valid_camera_dict(zones=[]))


def test_a_line_needs_exactly_two_points() -> None:
    bad = valid_camera_dict(
        zones=[],
        lines=[{"name": "gate", "points": [[0, 0], [10, 10], [20, 20]]}],
    )
    with pytest.raises(ConfigError, match="exactly two points"):
        CameraConfig.from_dict(bad)


def test_duplicate_camera_ids_are_refused() -> None:
    with pytest.raises(ConfigError, match="duplicate camera_id"):
        SiteConfig.from_dict(
            {"cameras": [valid_camera_dict(), valid_camera_dict()]}
        )


def test_site_config_yaml_round_trip(tmp_path) -> None:
    yaml = pytest.importorskip("yaml")
    path = tmp_path / "site.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "cameras": [valid_camera_dict()],
                "sinks": {"jsonl_path": str(tmp_path / "events.jsonl")},
            }
        ),
        encoding="utf-8",
    )
    from pipeline.config import load_site

    site = load_site(str(path))
    assert [c.camera_id for c in site.cameras] == ["front-gate"]
    assert site.sinks.hub_url is None


def test_build_camera_wires_a_replay_source_without_touching_a_camera(tmp_path) -> None:
    config = CameraConfig.from_dict(
        valid_camera_dict(clips={"enabled": False, "directory": str(tmp_path)})
    )
    sink = MemorySink()
    pipeline, source = build_camera(
        config, sink, clock=ManualClock(), source=ReplaySource(config.camera_id, [])
    )
    assert pipeline.camera_id == "front-gate"
    assert pipeline.detector.spec.name == "null"
    assert pipeline.run(source).frames == 0


def test_build_sink_journals_locally_before_it_talks_to_the_hub(tmp_path) -> None:
    """Order is the point: the record must survive the network and the power."""
    from pipeline.build import build_sink
    from pipeline.config import SinkConfig

    sink = build_sink(
        SinkConfig(
            jsonl_path=str(tmp_path / "events.jsonl"),
            hub_url="http://hub:8123/api/veyviz/vision",
        )
    )
    assert isinstance(sink, FanOutSink)
    assert isinstance(sink.sinks[0], JsonlSink)
    assert isinstance(sink.sinks[1], HttpSink)
    sink.close()
    assert os.path.exists(tmp_path / "events.jsonl")


def test_build_recorder_honours_the_off_switch(tmp_path) -> None:
    from pipeline.build import build_recorder
    from pipeline.config import ClipConfig

    assert build_recorder(ClipConfig(enabled=False), CAMERA) is None
    recorder = build_recorder(
        ClipConfig(directory=str(tmp_path), pre_roll_s=3, max_buffer_mb=8), CAMERA
    )
    assert recorder is not None
    assert recorder.buffer.max_bytes == 8 * 1024 * 1024
    # Per-camera directory, created up front: a clip that fails to write
    # because a directory is missing fails at the worst possible moment.
    assert os.path.isdir(tmp_path / CAMERA)


def test_every_registered_backend_that_needs_no_weights_can_be_built() -> None:
    for backend in ("scripted", "walker", "null"):
        detector = build_detector(backend)
        detector.load()
        assert detector.detect(frame(1)) == [] or detector.spec.name == "walker"


# ==========================================================================
# Discipline this package holds itself to
# ==========================================================================


def test_no_module_reads_the_wall_clock_outside_the_clock_adapter() -> None:
    """`docs/architecture.md` Rule 1, applied to edge vision.

    A dwell rule tested by waiting ninety real seconds is a dwell rule nobody
    runs. `tools/check_no_wallclock.py` does not scan `edge-vision/` -- it is
    owned by another part of the tree -- so the ban is enforced here instead.
    """
    banned = {
        ("time", "time"),
        ("time", "monotonic"),
        ("time", "sleep"),
        ("time", "perf_counter"),
        ("datetime", "now"),
        ("datetime", "utcnow"),
    }
    offenders = []
    for package in ("pipeline", "models"):
        root = os.path.join(EDGE_VISION, package)
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
            for filename in sorted(filenames):
                if not filename.endswith(".py") or filename == "clock.py":
                    continue
                path = os.path.join(dirpath, filename)
                tree = ast.parse(open(path, encoding="utf-8").read(), filename=path)
                for node in ast.walk(tree):
                    if not isinstance(node, ast.Call):
                        continue
                    func = node.func
                    if (
                        isinstance(func, ast.Attribute)
                        and isinstance(func.value, ast.Name)
                        and (func.value.id, func.attr) in banned
                    ):
                        offenders.append(
                            f"{package}/{filename}:{node.lineno}: "
                            f"{func.value.id}.{func.attr}()"
                        )
    assert not offenders, "wall-clock reads outside clock.py:\n" + "\n".join(offenders)


def test_the_pipeline_never_imports_a_model_runtime_at_module_scope() -> None:
    """CI, a laptop and a config check must all work with no torch installed.

    `models/rfdetr.py` imports rfdetr inside `_load()`. If that ever moves to
    the top of the file, importing anything from `models` starts costing a
    torch import -- or failing outright on a box that has no CUDA.
    """
    heavy = {"torch", "torchvision", "rfdetr", "cv2", "numpy", "supervision"}
    offenders = []
    for package in ("pipeline", "models"):
        root = os.path.join(EDGE_VISION, package)
        for filename in sorted(os.listdir(root)):
            if not filename.endswith(".py"):
                continue
            path = os.path.join(root, filename)
            tree = ast.parse(open(path, encoding="utf-8").read(), filename=path)
            for node in tree.body:  # module scope only
                roots = []
                if isinstance(node, ast.Import):
                    roots = [a.name.split(".")[0] for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    roots = [node.module.split(".")[0]]
                for name in roots:
                    if name in heavy:
                        offenders.append(f"{package}/{filename}:{node.lineno}: {name}")
    assert not offenders, "module-scope heavy imports:\n" + "\n".join(offenders)
