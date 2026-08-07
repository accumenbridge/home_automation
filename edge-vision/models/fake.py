"""Detectors that need no weights, no GPU and no network.

These are not toys. They are how the pipeline's behaviour is specified: a
scripted detector turns "a person walks down the drive, stops at the door for
forty seconds and leaves" into an exact sequence of boxes, which makes the
dwell rule's threshold something a test can sit either side of. A real model on
a real clip cannot do that -- it can only tell you the whole thing worked once.

`ScriptedDetector` is what CI runs. `WalkerDetector` generates a straight-line
walk analytically so a test can state motion in frame coordinates instead of
typing out three hundred boxes.
"""

from __future__ import annotations

import random
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from models.base import BaseDetector, DetectorSpec
from pipeline.types import BBox, Detection, Frame, PixelFormat

__all__ = [
    "ScriptedDetector",
    "WalkerDetector",
    "NullDetector",
    "FAKE_LABELS",
    "COCO_FAKE_LABELS",
    "RETAIL_FAKE_LABELS",
]

#: The COCO subset Veyviz acts on. Identical to `models.rfdetr.RFDETR_LABELS`'
#: values, so a house config written against a fake is valid against the real
#: model without edits.
COCO_FAKE_LABELS: Tuple[str, ...] = (
    "person",
    "car",
    "motorcycle",
    "bicycle",
    "dog",
    "cat",
)

#: The retail labels. **No shipped detector emits any of these.** RF-DETR's
#: COCO classes contain no "item on a belt", no "shelf gap" and no PPE, and
#: `docs/phase-6-review.md` §0.9 says so plainly.
#:
#: They are in the fakes' spec anyway, and for one specific reason: without
#: them a till camera could not be *commissioned* — `backend: null` is how an
#: installer proves an RTSP URL, a scan line and a clip path before anybody
#: argues about a model, and `CameraPipeline` refuses at build time any rule
#: watching for a label the configured detector cannot emit. That refusal is
#: correct and is deliberately left in place for the real backends: point a
#: till camera at `rfdetr-nano` and the build fails naming `item`, which is the
#: box telling the installer the model does not exist yet rather than running
#: all day and reporting an honest-looking shop.
RETAIL_FAKE_LABELS: Tuple[str, ...] = ("item", "shelf_gap", "helmet", "vest")

FAKE_LABELS: Tuple[str, ...] = COCO_FAKE_LABELS + RETAIL_FAKE_LABELS


def _spec(name: str, device: str = "fake") -> DetectorSpec:
    return DetectorSpec(
        name=name,
        licence="Apache-2.0",
        labels=FAKE_LABELS,
        input_size=(640, 640),
        accepts=(PixelFormat.OPAQUE, PixelFormat.RGB24, PixelFormat.BGR24),
        device=device,
        meta={"synthetic": True},
    )


class ScriptedDetector(BaseDetector):
    """Returns exactly what the script says for each frame sequence number.

    The script is ``{seq: [Detection, ...]}``. A sequence number with no entry
    yields nothing, which is how a test says "the person left the frame".

    ``jitter`` adds a seeded pixel wobble to every box, so a test can prove the
    tracker survives a detector that is not pixel-stable without the test
    itself becoming unrepeatable. The generator is seeded per instance and
    never touches the global one.
    """

    def __init__(
        self,
        script: Mapping[int, Sequence[Detection]],
        *,
        name: str = "scripted",
        jitter: float = 0.0,
        seed: int = 20260807,
        score_threshold: float = 0.0,
        labels: Optional[Sequence[str]] = None,
        # Ignored, and accepted for the same reason `NullDetector` accepts it:
        # `models/registry.py` passes a uniform set of keywords from the
        # config, so a backend missing one of them cannot be named in a config
        # file at all. `backend: scripted` used to raise a TypeError from
        # inside `build_detector`, which is the least useful place for a
        # commissioning mistake to surface.
        max_detections: int = 50,
    ):
        super().__init__(
            _spec(name), score_threshold=score_threshold, labels=labels
        )
        self._script: Dict[int, List[Detection]] = {
            int(k): list(v) for k, v in script.items()
        }
        self._jitter = float(jitter)
        self._rng = random.Random(seed)
        self.calls = 0

    def _raw_detect(self, frame: Frame) -> Sequence[Detection]:
        self.calls += 1
        dets = self._script.get(frame.seq, ())
        if not self._jitter:
            return dets
        out = []
        for det in dets:
            dx = self._rng.uniform(-self._jitter, self._jitter)
            dy = self._rng.uniform(-self._jitter, self._jitter)
            b = det.box
            out.append(
                Detection(
                    label=det.label,
                    score=det.score,
                    box=BBox(b.x1 + dx, b.y1 + dy, b.x2 + dx, b.y2 + dy),
                    class_id=det.class_id,
                )
            )
        return out


class WalkerDetector(BaseDetector):
    """One subject moving in a straight line at a constant speed.

    Expressed in *frame coordinates per second* rather than per frame, so a
    test that changes the frame rate does not have to restate the motion.
    Frames outside ``[start_ts, end_ts]`` produce nothing.
    """

    def __init__(
        self,
        *,
        label: str = "person",
        start: Tuple[float, float] = (0.0, 500.0),
        velocity: Tuple[float, float] = (60.0, 0.0),
        size: Tuple[float, float] = (60.0, 160.0),
        score: float = 0.9,
        start_ts: float = 0.0,
        end_ts: float = float("inf"),
        name: str = "walker",
        score_threshold: float = 0.0,
        labels: Optional[Sequence[str]] = None,
        max_detections: int = 50,
    ):
        super().__init__(
            _spec(name),
            score_threshold=score_threshold,
            labels=labels,
            max_detections=max_detections,
        )
        self.label = label
        self.start = start
        self.velocity = velocity
        self.size = size
        self.score = score
        self.start_ts = start_ts
        self.end_ts = end_ts
        self._t0: Optional[float] = None

    def _raw_detect(self, frame: Frame) -> Sequence[Detection]:
        if self._t0 is None:
            self._t0 = frame.ts
        t = frame.ts - self._t0
        if t < self.start_ts or t > self.end_ts:
            return ()
        w, h = self.size
        cx = self.start[0] + self.velocity[0] * t
        cy = self.start[1] + self.velocity[1] * t
        box = BBox(cx - w / 2, cy - h, cx + w / 2, cy)
        if box.x2 < 0 or box.x1 > frame.width or box.y2 < 0 or box.y1 > frame.height:
            return ()
        return (Detection(label=self.label, score=self.score, box=box),)


class NullDetector(BaseDetector):
    """Detects nothing, forever.

    Used to bring a camera up with inference disabled -- commissioning a site,
    checking an RTSP URL and a clip path work before anyone argues about
    thresholds -- and as the control case in tests that must prove an event
    came from a detection rather than from the plumbing.
    """

    def __init__(
        self,
        name: str = "null",
        *,
        score_threshold: float = 0.0,
        labels: Optional[Sequence[str]] = None,
        max_detections: int = 50,
    ):
        # Accepts the same keyword arguments as every other backend even
        # though it ignores all of them: `models/registry.py` passes a uniform
        # set from the config, and a backend that cannot be swapped in without
        # editing the config is not really a plug.
        super().__init__(
            _spec(name, device="none"),
            score_threshold=score_threshold,
            labels=labels,
            max_detections=max_detections,
        )

    def _raw_detect(self, frame: Frame) -> Sequence[Detection]:
        return ()
