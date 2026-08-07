"""A detector that really looks at the pixels -- of a synthetic frame.

`ScriptedDetector` in `models/fake.py` hands the tracker a table of boxes. That
is the right tool for pinning one rule's threshold, and it is the wrong tool for
measuring precision and recall, because the detections it produces were written
by the same person who wrote the expected answer.

`BlobDetector` searches the frame for the fixture palette and reports what it
finds. Nothing tells it where the objects are. When an occluder cuts across an
item its confidence falls; when the renderer drops an object for two frames it
returns nothing and the tracker has to coast; when a one-frame spurious blob is
painted in the corner it detects that too, and the pipeline's `min_hits`
confirmation is what has to reject it. Those are the mechanisms the accuracy
numbers are actually measuring.

**It is not a model.** It cannot see a person, it has never been near a
photograph, and its "confidence" is a fill ratio. It stands in for the *shape*
of a detector -- boxes, labels, scores, misses, spurious hits -- so that
everything above the detector can be measured against ground truth on a laptop
with no GPU and no weights. What a real RF-DETR does to these numbers is
unknown and is the first thing `docs/phase-6-review.md` says must be measured
on real footage.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Tuple

from models.base import BaseDetector, DetectorSpec
from pipeline.types import BBox, Detection, Frame, PixelFormat

from .render import PALETTE

__all__ = ["BlobDetector", "FIXTURE_LABELS", "NOMINAL_AREA"]

FIXTURE_LABELS: Tuple[str, ...] = tuple(sorted(PALETTE))

#: Pixel area of an unobstructed object of each label, matching the sizes the
#: scenes draw. The detector's "confidence" is the observed area over this,
#: which is a **proxy** and not a model output: it exists so that an object
#: half-hidden behind an occluder arrives with a lower score, the way a real
#: detector's would, and so a rule's `min_confidence` has something to bite on.
#: Nothing about the numeric value of this score transfers to a real model.
NOMINAL_AREA: Dict[str, int] = {
    "person": 18 * 60,
    "item": 24 * 20,
    "helmet": 14 * 10,
    "vest": 20 * 18,
    "shelf_gap": 30 * 24,
}


class _Run:
    __slots__ = ("y", "x1", "x2")

    def __init__(self, y: int, x1: int, x2: int):
        self.y = y
        self.x1 = x1
        self.x2 = x2


class BlobDetector(BaseDetector):
    """Finds solid runs of each palette colour and groups them into boxes.

    ``row_step`` samples every Nth row. Two is plenty for objects eighteen
    pixels tall and it roughly halves the work; it is also honest about a real
    constraint, since an RK3588 pulling four cameras does not get to look at
    every pixel either.
    """

    def __init__(
        self,
        *,
        name: str = "blob",
        row_step: int = 2,
        min_area: int = 60,
        labels: Optional[Sequence[str]] = None,
        score_threshold: float = 0.0,
        max_detections: int = 50,
        nominal_area: Optional[Dict[str, int]] = None,
    ):
        super().__init__(
            DetectorSpec(
                name=name,
                # The fixture's own code, under this repository's licence. No
                # weights, no third-party model: nothing here can drag an AGPL
                # dependency into the inference path (see `models/base.py`).
                licence="Apache-2.0",
                labels=FIXTURE_LABELS,
                input_size=(0, 0),
                accepts=(PixelFormat.RGB24,),
                device="fixture",
                meta={"synthetic": True, "not_a_model": True},
            ),
            score_threshold=score_threshold,
            labels=labels,
            max_detections=max_detections,
        )
        self.row_step = max(1, int(row_step))
        self.min_area = int(min_area)
        self.nominal_area = dict(nominal_area or NOMINAL_AREA)
        self.frames_seen = 0

    def _raw_detect(self, frame: Frame) -> Sequence[Detection]:
        self.frames_seen += 1
        data: bytes = frame.data
        width, height = frame.width, frame.height
        stride = width * 3
        out: List[Detection] = []
        for label in self.labels:
            triple = bytes(PALETTE[label])
            runs = self._runs(data, stride, width, height, triple)
            nominal = max(1, self.nominal_area.get(label, self.min_area))
            for box, _matched in self._group(runs):
                x1, y1, x2, y2 = box
                area = max(1, (x2 - x1) * (y2 - y1))
                if area < self.min_area:
                    continue
                # Confidence as visible area over nominal area. An
                # unobstructed object scores 1.0; a hand across the top half
                # of it scores about 0.65; a sliver scores low enough that a
                # rule with a sensible min_confidence declines to act on it.
                score = round(min(1.0, 0.30 + 0.70 * (area / nominal)), 4)
                out.append(
                    Detection(
                        label=label,
                        score=score,
                        box=BBox(float(x1), float(y1), float(x2), float(y2)),
                    )
                )
        return out

    def _runs(
        self, data: bytes, stride: int, width: int, height: int, triple: bytes
    ) -> List[_Run]:
        runs: List[_Run] = []
        for y in range(0, height, self.row_step):
            row = data[y * stride : (y + 1) * stride]
            pos = 0
            while True:
                idx = row.find(triple, pos)
                if idx < 0:
                    break
                if idx % 3:
                    # A match straddling two pixels. Real for arbitrary
                    # palettes and always spurious, so step past it rather
                    # than reporting a one-pixel object.
                    pos = idx + 1
                    continue
                x1 = idx // 3
                x = x1
                while x < width and row[x * 3 : x * 3 + 3] == triple:
                    x += 1
                runs.append(_Run(y, x1, x))
                pos = x * 3
        return runs

    def _group(
        self, runs: Sequence[_Run]
    ) -> List[Tuple[Tuple[int, int, int, int], int]]:
        """Union runs that overlap in x on adjacent sampled rows.

        Two items on the belt at once must come back as two detections, not one
        box around both -- which is why this groups rather than taking the
        extent of every run of a colour.
        """
        components: List[Dict[str, int]] = []
        open_now: List[int] = []
        last_y: Optional[int] = None
        for run in runs:
            if last_y is None or run.y != last_y:
                open_now = [
                    i
                    for i in range(len(components))
                    if components[i]["y2"] >= (run.y - self.row_step)
                ]
                last_y = run.y
            hit = -1
            for index in open_now:
                comp = components[index]
                if run.x1 < comp["x2"] and comp["x1"] < run.x2:
                    hit = index
                    break
            if hit < 0:
                components.append(
                    {
                        "x1": run.x1,
                        "x2": run.x2,
                        "y1": run.y,
                        "y2": run.y + self.row_step,
                        "matched": run.x2 - run.x1,
                    }
                )
                open_now.append(len(components) - 1)
            else:
                comp = components[hit]
                comp["x1"] = min(comp["x1"], run.x1)
                comp["x2"] = max(comp["x2"], run.x2)
                comp["y2"] = run.y + self.row_step
                comp["matched"] += run.x2 - run.x1
        return [
            ((c["x1"], c["y1"], c["x2"], c["y2"]), c["matched"]) for c in components
        ]
