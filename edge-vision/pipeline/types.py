"""The vocabulary every stage of the vision pipeline speaks.

Nothing in here imports a codec, a model runtime or a network client. That is
deliberate: the pipeline's correctness is about *what a frame means*, not about
how the pixels arrived, and the whole test suite has to run on a laptop with no
GPU, no weights and no network.

Two decisions in this file are load-bearing and worth stating out loud.

**A frame's payload is opaque.** ``Frame.data`` is whatever the source produced
-- raw ``bytes`` from an ffmpeg pipe on the RK3588, a numpy array, a DMA buffer
handle. Only the detector that was configured for that source interprets it.
The tracker, the rule engine and the clip recorder never touch it, so they can
be tested with payloads that are literally ``b""`` and still prove the thing
they are responsible for.

**Coordinates are pixels in the frame's own resolution, top-left origin.** Not
normalised. A detector that runs at 640x640 on a 1920x1080 stream is
responsible for scaling its own output back before it returns, because a zone
polygon a customer drew on a 1080p snapshot has to keep meaning the same thing
when somebody changes the model's input size.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Sequence, Tuple

__all__ = [
    "BBox",
    "Frame",
    "Detection",
    "Track",
    "TrackState",
    "TrackUpdate",
    "PixelFormat",
]


class PixelFormat(str, Enum):
    """How to read ``Frame.data``, for the code that actually reads it."""

    RGB24 = "rgb24"
    BGR24 = "bgr24"
    NV12 = "nv12"
    #: A frame whose payload is meaningless -- used by tests and by the
    #: synthetic sources. A real detector must refuse it rather than guess.
    OPAQUE = "opaque"


@dataclass(frozen=True)
class BBox:
    """An axis-aligned box in frame pixels, ``x1 <= x2`` and ``y1 <= y2``."""

    x1: float
    y1: float
    x2: float
    y2: float

    def __post_init__(self) -> None:
        if self.x2 < self.x1 or self.y2 < self.y1:
            raise ValueError(
                f"degenerate box: ({self.x1}, {self.y1}) -> ({self.x2}, {self.y2})"
            )

    @property
    def width(self) -> float:
        return self.x2 - self.x1

    @property
    def height(self) -> float:
        return self.y2 - self.y1

    @property
    def area(self) -> float:
        return self.width * self.height

    @property
    def centre(self) -> Tuple[float, float]:
        return ((self.x1 + self.x2) / 2.0, (self.y1 + self.y2) / 2.0)

    @property
    def foot(self) -> Tuple[float, float]:
        """Bottom-centre: where the subject touches the floor.

        Zone membership uses this rather than the centroid. A person standing
        at the edge of a driveway zone has a centroid a metre and a half up in
        the air, and on a wall-mounted camera that centroid sits well outside
        the polygon the customer drew on the ground.
        """
        return ((self.x1 + self.x2) / 2.0, self.y2)

    def iou(self, other: "BBox") -> float:
        ix1 = max(self.x1, other.x1)
        iy1 = max(self.y1, other.y1)
        ix2 = min(self.x2, other.x2)
        iy2 = min(self.y2, other.y2)
        iw = max(0.0, ix2 - ix1)
        ih = max(0.0, iy2 - iy1)
        inter = iw * ih
        union = self.area + other.area - inter
        if union <= 0.0:
            return 0.0
        return inter / union

    def clip_to(self, width: int, height: int) -> "BBox":
        """Clamp into the frame. Detectors overshoot at the edges."""
        return BBox(
            max(0.0, min(float(width), self.x1)),
            max(0.0, min(float(height), self.y1)),
            max(0.0, min(float(width), self.x2)),
            max(0.0, min(float(height), self.y2)),
        )

    def scaled(self, sx: float, sy: float) -> "BBox":
        return BBox(self.x1 * sx, self.y1 * sy, self.x2 * sx, self.y2 * sy)

    def as_tuple(self) -> Tuple[float, float, float, float]:
        return (self.x1, self.y1, self.x2, self.y2)

    def as_ints(self) -> Tuple[int, int, int, int]:
        return (round(self.x1), round(self.y1), round(self.x2), round(self.y2))


@dataclass(frozen=True)
class Frame:
    """One decoded picture, plus everything downstream needs to reason about it.

    ``ts`` is seconds on the pipeline clock, monotonic, taken when the frame
    left the decoder. It is not wall-clock and it is not the camera's RTP
    timestamp; events carry a separate wall-clock field for the customer's
    benefit, set once at the edge of the system.
    """

    camera_id: str
    seq: int
    ts: float
    width: int
    height: int
    pixel_format: PixelFormat = PixelFormat.OPAQUE
    data: Any = None
    #: Set when the source dropped frames before this one -- a stalled decoder
    #: or a camera that reconnected. The tracker widens its association window
    #: after a gap instead of splitting one person into two track ids.
    gap_before: bool = False

    @property
    def nbytes(self) -> int:
        try:
            return len(self.data)  # type: ignore[arg-type]
        except TypeError:
            return 0


@dataclass(frozen=True)
class Detection:
    """One object the detector believes is in one frame.

    No identity: two detections in consecutive frames are not claimed to be the
    same person. That claim is the tracker's, and keeping it out of here is what
    lets the detector be swapped without touching any rule.
    """

    label: str
    score: float
    box: BBox
    #: The detector's own class index, kept for debugging a label map. Never
    #: used for logic -- rules match on ``label``.
    class_id: Optional[int] = None

    def __post_init__(self) -> None:
        if not 0.0 <= self.score <= 1.0:
            raise ValueError(f"score out of range: {self.score}")
        if not self.label:
            raise ValueError("detection with an empty label")


class TrackState(str, Enum):
    #: Seen at least once, not yet often enough to be believed.
    TENTATIVE = "tentative"
    #: Seen ``min_hits`` times. Only confirmed tracks reach the rule engine.
    CONFIRMED = "confirmed"
    #: Not matched recently. Kept briefly so an occlusion does not mint a new id.
    COASTING = "coasting"
    #: Removed. Terminal.
    LOST = "lost"


@dataclass
class Track:
    """A subject followed across frames.

    Mutable on purpose: the tracker owns it and the rule engine reads it. The
    rule engine must not mutate it, and there is a test that would notice.
    """

    track_id: int
    camera_id: str
    label: str
    box: BBox
    score: float
    first_ts: float
    last_ts: float
    hits: int = 1
    misses: int = 0
    state: TrackState = TrackState.TENTATIVE
    #: Foot points, oldest first, capped by the tracker. Line-crossing reads
    #: the last two; nothing reads further back today.
    path: List[Tuple[float, float]] = field(default_factory=list)

    @property
    def age(self) -> float:
        return self.last_ts - self.first_ts

    @property
    def foot(self) -> Tuple[float, float]:
        return self.box.foot

    def snapshot(self) -> Dict[str, Any]:
        """A plain-dict copy for an event payload. No pixels, ever."""
        return {
            "track_id": self.track_id,
            "camera_id": self.camera_id,
            "label": self.label,
            "score": round(self.score, 4),
            "box": [round(v, 1) for v in self.box.as_tuple()],
            "age_s": round(self.age, 3),
            "hits": self.hits,
        }


@dataclass(frozen=True)
class TrackUpdate:
    """What one ``Tracker.update()`` call did, for the pipeline to act on."""

    ts: float
    active: Sequence[Track]
    started: Sequence[Track]
    ended: Sequence[Track]

    @property
    def confirmed(self) -> List[Track]:
        return [t for t in self.active if t.state is TrackState.CONFIRMED]
