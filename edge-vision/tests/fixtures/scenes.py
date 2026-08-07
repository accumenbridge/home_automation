"""Loading a fixture scene and running the real pipeline over it.

A scene is a JSON file in `data/`. It holds two different kinds of thing and
the separation matters:

* **The stimulus** -- frame size, frame rate, the objects and how they move,
  the noise seed, the POS log. This is turned into pixels by `render.py` and
  into detections by `detector.py`, and neither of those is allowed to look at
  the second half.
* **The ground truth** -- how many items were on the belt in each basket, how
  many of them were never rung, how many people went in and out. Written by
  hand, by a person reading the stimulus and saying what it depicts. It is the
  label set, and it is the thing the pipeline is scored against.

That separation is the whole reason these fixtures are worth anything. Ground
truth produced by running the system and recording what it said measures
nothing except that the system is consistent with itself. `test_accuracy.py`
also cross-checks the hand-written totals against the scene's own object list,
so a fixture whose labels do not match its own stimulus fails as a fixture
before it can quietly move a precision figure.

The pipeline assembled here is the production one: `CameraPipeline`,
`IoUTracker`, the real `RuleEngine`, the real correlator. Only the detector and
the frames are synthetic.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from pipeline.clips import MemoryClipWriter
from pipeline.clock import ManualClock
from pipeline.events import Event, MemorySink
from pipeline.geometry import Polygon, Segment
from pipeline.pipeline import CameraPipeline
from pipeline.rules import Rule
from pipeline.rules.clipping import RetroClipper
from pipeline.rules.nonscan import (
    ItemPass,
    NonScanCorrelator,
    NonScanIncident,
    PosBasket,
    PosLineItem,
    ScanLineRule,
    TillOutcome,
)
from pipeline.rules.tuning import NonScanTuning
from pipeline.tracker import IoUTracker
from pipeline.types import Frame

from .detector import BlobDetector
from .render import SceneObject, render_scene

__all__ = [
    "DATA_DIR",
    "Scene",
    "TillRun",
    "RuleRun",
    "load_scene",
    "scene_names",
    "run_till_scene",
    "run_rule_scene",
]

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


def scene_names() -> List[str]:
    return sorted(
        f[:-5] for f in os.listdir(DATA_DIR) if f.endswith(".json")
    )


@dataclass(frozen=True)
class Scene:
    """One fixture: the stimulus, the labels, and nothing derived from a run."""

    raw: Dict[str, Any]
    path: str

    # -- identity ----------------------------------------------------------

    @property
    def scene_id(self) -> str:
        return str(self.raw["scene_id"])

    @property
    def kind(self) -> str:
        return str(self.raw["kind"])

    @property
    def camera_id(self) -> str:
        return str(self.raw["camera_id"])

    @property
    def site_id(self) -> str:
        return str(self.raw.get("site_id", "fixture-site"))

    @property
    def till_id(self) -> str:
        return str(self.raw.get("till_id", "till-1"))

    # -- stimulus ----------------------------------------------------------

    @property
    def width(self) -> int:
        return int(self.raw["width"])

    @property
    def height(self) -> int:
        return int(self.raw["height"])

    @property
    def fps(self) -> float:
        return float(self.raw["fps"])

    @property
    def duration_s(self) -> float:
        return float(self.raw["duration_s"])

    @property
    def wall_start(self) -> float:
        return float(self.raw["wall_start"])

    @property
    def till_clock_offset_s(self) -> float:
        """Seconds the till's clock reads ahead of this box's.

        A scene knob, not a tuning knob. Two unsynchronised machines is the
        normal state of a shop counter, and a correlator that only works when
        they agree is a correlator that works in the office.
        """
        return float(self.raw.get("till_clock_offset_s", 0.0))

    @property
    def objects(self) -> List[SceneObject]:
        return [SceneObject.from_dict(o) for o in self.raw.get("objects", [])]

    @property
    def false_blobs(self) -> List[Dict[str, Any]]:
        return list(self.raw.get("false_blobs", []))

    @property
    def gaps_at_s(self) -> List[float]:
        return [float(g) for g in self.raw.get("gaps_at_s", [])]

    def frames(self) -> Iterator[Frame]:
        return render_scene(
            camera_id=self.camera_id,
            width=self.width,
            height=self.height,
            fps=self.fps,
            duration_s=self.duration_s,
            objects=self.objects,
            seed=int(self.raw.get("seed", 1)),
            false_blobs=self.false_blobs,
            noise_pixels=int(self.raw.get("noise_pixels", 0)),
            gaps_at_s=self.gaps_at_s,
        )

    # -- geometry ----------------------------------------------------------

    def line(self, name: str) -> Segment:
        pts = self.raw["geometry"]["lines"][name]
        return Segment(name, (pts[0][0], pts[0][1]), (pts[1][0], pts[1][1]))

    def zone(self, name: str) -> Polygon:
        return Polygon(name, self.raw["geometry"]["zones"][name])

    # -- the POS half ------------------------------------------------------

    def baskets(self) -> List[PosBasket]:
        offset = self.wall_start + self.till_clock_offset_s
        out: List[PosBasket] = []
        for raw in self.raw.get("baskets", []):
            lines = tuple(
                PosLineItem(
                    sku=str(l["sku"]),
                    description=str(l.get("description", l["sku"])),
                    quantity=float(l.get("quantity", 1)),
                    rupees=float(l.get("rupees", 0.0)),
                    at=offset + float(l["at_s"]),
                    voided=bool(l.get("voided", False)),
                )
                for l in raw.get("lines", [])
            )
            out.append(
                PosBasket(
                    basket_id=str(raw["id"]),
                    site_id=self.site_id,
                    till_id=self.till_id,
                    opened_at=offset + float(raw["opened_s"]),
                    closed_at=offset + float(raw["closed_s"]),
                    lines=lines,
                    cashier_id=raw.get("cashier_id"),
                    cashier_name=raw.get("cashier_name"),
                    total_rupees=sum(l.rupees for l in lines if not l.voided),
                )
            )
        out.sort(key=lambda b: (b.closed_at, b.basket_id))
        return out

    # -- labels ------------------------------------------------------------

    @property
    def truth(self) -> Dict[str, Any]:
        return dict(self.raw["ground_truth"])

    def basket_truth(self) -> Dict[str, Dict[str, int]]:
        return {
            str(b["id"]): dict(b["truth"]) for b in self.raw.get("baskets", [])
        }

    def items_by_basket(self) -> Dict[str, int]:
        """Objects in the stimulus that belong to each basket.

        Cross-checked against the hand-written ``truth.items_on_belt`` so a
        fixture cannot describe a scene it does not contain.
        """
        counts: Dict[str, int] = {}
        for obj in self.objects:
            if obj.label == "item" and obj.basket:
                counts[obj.basket] = counts.get(obj.basket, 0) + 1
        return counts


def load_scene(name: str) -> Scene:
    path = os.path.join(DATA_DIR, f"{name}.json")
    with open(path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    if raw.get("scene_id") != name:
        raise ValueError(
            f"{path}: scene_id {raw.get('scene_id')!r} does not match its "
            f"filename {name!r}; a fixture that lies about its own name is a "
            "fixture somebody will run and misattribute"
        )
    return Scene(raw=raw, path=path)


# ==========================================================================
# Running a scene
# ==========================================================================


@dataclass
class TillRun:
    scene: Scene
    events: List[Event] = field(default_factory=list)
    passes: List[ItemPass] = field(default_factory=list)
    outcomes: List[TillOutcome] = field(default_factory=list)
    frames: int = 0
    digest: str = ""

    @property
    def incidents(self) -> List[NonScanIncident]:
        return [o.incident for o in self.outcomes if o.incident is not None]

    @property
    def unjudged(self) -> List[TillOutcome]:
        return [o for o in self.outcomes if o.unjudged is not None]

    def incidents_by_basket(self) -> Dict[str, NonScanIncident]:
        return {i.basket_id: i for i in self.incidents}


def run_till_scene(
    scene: Scene,
    tuning: NonScanTuning,
    *,
    tuning_revision: int = 1,
    tuning_fingerprint: str = "fixture",
    min_hits: int = 3,
    pos_export_delay_s: float = 2.0,
    with_clips: bool = True,
) -> TillRun:
    """The full till path: pixels in, incidents out.

    Baskets are ingested when their POS export would actually have landed --
    after the basket closed, plus the tail, plus an export delay -- rather than
    all at the end. That ordering is not cosmetic: it is what puts real
    pressure on the retrospective clip buffer, which is the part of this
    feature most likely to be silently too short on a real box.
    """
    clock = ManualClock(start=0.0, wall_start=scene.wall_start)
    detector = BlobDetector()
    rule = ScanLineRule(
        f"{scene.camera_id}.scan",
        scene.line("scan"),
        till_id=scene.till_id,
        labels=("item",),
        direction=str(scene.raw["geometry"].get("scan_direction", "forward")),
        min_score=0.0,
        lockout_s=tuning.repeat_pass_lockout_s,
    )
    clipper = (
        RetroClipper(
            MemoryClipWriter(),
            buffer_s=tuning.clip_buffer_s,
            max_frames=4000,
            max_bytes=512 * 1024 * 1024,
        )
        if with_clips
        else None
    )
    correlator = NonScanCorrelator(
        site_id=scene.site_id,
        till_id=scene.till_id,
        camera_id=scene.camera_id,
        tuning=tuning,
        tuning_revision=tuning_revision,
        tuning_fingerprint=tuning_fingerprint,
        clipper=clipper,
    )
    sink = MemorySink()
    pipeline = CameraPipeline(
        scene.camera_id,
        detector=detector,
        rules=[rule],
        sink=sink,
        recorder=None,
        tracker=IoUTracker(iou_threshold=0.2, min_hits=min_hits, max_age_s=1.0),
        clock=clock,
        detect_every=1,
    )
    pipeline.start()

    run = TillRun(scene=scene)
    pending = scene.baskets()
    index = 0
    digest_frames: List[Frame] = []

    for frame in scene.frames():
        clock.advance(frame.ts - clock.monotonic())
        if frame.gap_before:
            # The pipeline resets the tracker on a gap; the retail rules need
            # telling too, because a gap is the thing that turns one item into
            # two passes. Wiring this into `CameraPipeline` itself is follow-up
            # work recorded in `docs/phase-6-review.md` -- that file belongs to
            # another workflow this week.
            rule.note_gap(frame.ts)
            correlator.note_stream_gap(clock.wall())
        if clipper is not None:
            clipper.observe(frame)
        run.events.extend(pipeline.process(frame))
        run.frames += 1
        digest_frames.append(frame)
        drained = rule.drain()
        run.passes.extend(drained)
        correlator.observe_passes(drained)

        now = clock.wall()
        while index < len(pending):
            basket = pending[index]
            ready_at = basket.closed_at + tuning.basket_tail_s + pos_export_delay_s
            if ready_at > now:
                break
            run.outcomes.extend(correlator.ingest_basket(basket))
            index += 1

    for basket in pending[index:]:
        run.outcomes.extend(correlator.ingest_basket(basket))
    run.outcomes.extend(correlator.flush())
    run.outcomes.extend(correlator.sweep(clock.wall() + 3600.0))
    pipeline.stop()

    from .render import stream_digest

    run.digest = stream_digest(digest_frames)
    return run


@dataclass
class RuleRun:
    scene: Scene
    events: List[Event] = field(default_factory=list)
    rules: Tuple[Rule, ...] = ()
    frames: int = 0
    digest: str = ""

    def of_kind(self, kind: Any) -> List[Event]:
        return [e for e in self.events if e.kind is kind]


def run_rule_scene(
    scene: Scene,
    rules: Sequence[Rule],
    *,
    min_hits: int = 3,
    iou_threshold: float = 0.2,
    max_age_s: float = 1.0,
    labels: Optional[Sequence[str]] = None,
) -> RuleRun:
    """One scene through the pipeline with an arbitrary rule set attached."""
    clock = ManualClock(start=0.0, wall_start=scene.wall_start)
    detector = BlobDetector(labels=labels)
    sink = MemorySink()
    pipeline = CameraPipeline(
        scene.camera_id,
        detector=detector,
        rules=list(rules),
        sink=sink,
        recorder=None,
        tracker=IoUTracker(
            iou_threshold=iou_threshold, min_hits=min_hits, max_age_s=max_age_s
        ),
        clock=clock,
        detect_every=1,
    )
    pipeline.start()
    run = RuleRun(scene=scene, rules=tuple(rules))
    frames: List[Frame] = []
    for frame in scene.frames():
        clock.advance(frame.ts - clock.monotonic())
        run.events.extend(pipeline.process(frame))
        run.frames += 1
        frames.append(frame)
    pipeline.stop()

    from .render import stream_digest

    run.digest = stream_digest(frames)
    return run
