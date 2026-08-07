"""A deterministic software renderer for the fixture scenes.

WHAT THIS IS, SAID PLAINLY
--------------------------
These are **synthetic frames**. Coloured rectangles on a grey background, moved
along straight lines by arithmetic. They are not video of a shop, they contain
no people, and no accuracy number measured against them is a claim about how
this system behaves on real footage. `docs/phase-6-review.md` says exactly what
they do and do not prove, and it says it in the first section rather than a
footnote.

WHY THEY EXIST ANYWAY
---------------------
The alternative was a scripted detector -- a table saying "on frame 41, here is
a box" -- and that tests the rule engine against a fiction of the detector's
own choosing. Rendering pixels and then finding them again means the tracker,
the confirmation threshold, the line geometry and the correlator all run on
input that came out of a pixel search, with occlusion, dropout, stream gaps and
spurious blobs in it. The pipeline is exercised end to end and the failures it
produces are its own.

DETERMINISM IS A REQUIREMENT, NOT A CONVENIENCE
----------------------------------------------
Every pixel is a pure function of the scene JSON and the seed. The noise draws
from a per-frame `random.Random`, never the global one -- `docs/architecture.md`
Rule 1, which bans unseeded randomness because a scenario that fails one run in
twenty gets re-run rather than read. `test_accuracy.py` asserts a SHA-256 over
the whole rendered stream of each scene, so a change to this file that shifts
the frames by a pixel fails loudly instead of quietly moving a precision figure.
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

from pipeline.types import Frame, PixelFormat

__all__ = [
    "PALETTE",
    "SceneObject",
    "render_frame",
    "render_scene",
    "stream_digest",
    "background_for",
]

#: Label -> RGB. Chosen so that (a) no two are within reach of each other,
#: (b) none is a grey, and the background and the noise are *only* greys, so a
#: false detection can never be produced by the background -- when a fixture
#: shows a false positive it is because the fixture deliberately put one there.
PALETTE: Dict[str, Tuple[int, int, int]] = {
    "person": (220, 40, 40),
    "item": (40, 200, 90),
    "helmet": (250, 205, 20),
    "vest": (255, 120, 0),
    "shelf_gap": (30, 60, 220),
}

#: Drawn over other things and never detected: a hand, a trolley, a pillar.
OCCLUDER_COLOUR = (70, 70, 70)


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


@dataclass(frozen=True)
class SceneObject:
    """One thing in the scene, and everything that can happen to it.

    Motion is either ``from``/``to`` (a straight line at constant speed, which
    is what an item on a belt actually does) or an explicit ``path`` of
    ``[t, x, y]`` waypoints, which is what a person in a queue does.
    """

    object_id: str
    label: str
    enter_s: float
    exit_s: float
    size: Tuple[float, float]
    start: Optional[Tuple[float, float]] = None
    end: Optional[Tuple[float, float]] = None
    path: Sequence[Tuple[float, float, float]] = ()
    #: Intervals in scene seconds where an occluder is drawn across the top of
    #: the object. The visible area shrinks and the detector's confidence falls
    #: with it, the way a real one's does behind a hand or a trolley.
    occluded: Sequence[Tuple[float, float]] = ()
    #: How much of the object's height the occluder covers, 0..1. Above about
    #: 0.7 the remaining sliver scores under a sensible `min_confidence`, which
    #: is how a fixture states "the camera could not really see this".
    occlusion_fraction: float = 0.5
    #: Intervals where the object is not drawn at all: the detector misses it.
    dropout: Sequence[Tuple[float, float]] = ()
    #: Higher draws later, so it covers what is underneath.
    z: int = 0
    #: Attaches this object to a POS basket, for the till scenes.
    basket: Optional[str] = None

    @staticmethod
    def from_dict(raw: Dict) -> "SceneObject":
        return SceneObject(
            object_id=str(raw["id"]),
            label=str(raw["label"]),
            enter_s=float(raw["enter_s"]),
            exit_s=float(raw["exit_s"]),
            size=(float(raw["size"][0]), float(raw["size"][1])),
            start=None if "from" not in raw else (float(raw["from"][0]), float(raw["from"][1])),
            end=None if "to" not in raw else (float(raw["to"][0]), float(raw["to"][1])),
            path=tuple((float(p[0]), float(p[1]), float(p[2])) for p in raw.get("path", ())),
            occluded=tuple((float(a), float(b)) for a, b in raw.get("occluded", ())),
            dropout=tuple((float(a), float(b)) for a, b in raw.get("dropout", ())),
            occlusion_fraction=float(raw.get("occlusion_fraction", 0.5)),
            z=int(raw.get("z", 0)),
            basket=raw.get("basket"),
        )

    def centre_at(self, t: float) -> Optional[Tuple[float, float]]:
        if t < self.enter_s or t > self.exit_s:
            return None
        if self.path:
            return self._path_centre(t)
        if self.start is None or self.end is None:
            raise ValueError(
                f"object {self.object_id!r} has neither a path nor from/to"
            )
        span = self.exit_s - self.enter_s
        f = 0.0 if span <= 0 else (t - self.enter_s) / span
        return (_lerp(self.start[0], self.end[0], f), _lerp(self.start[1], self.end[1], f))

    def _path_centre(self, t: float) -> Tuple[float, float]:
        points = self.path
        if t <= points[0][0]:
            return (points[0][1], points[0][2])
        for (t0, x0, y0), (t1, x1, y1) in zip(points, points[1:]):
            if t0 <= t <= t1:
                f = 0.0 if t1 == t0 else (t - t0) / (t1 - t0)
                return (_lerp(x0, x1, f), _lerp(y0, y1, f))
        return (points[-1][1], points[-1][2])

    def box_at(self, t: float) -> Optional[Tuple[int, int, int, int]]:
        """Bottom-centred, like a subject standing on the floor."""
        centre = self.centre_at(t)
        if centre is None:
            return None
        w, h = self.size
        cx, cy = centre
        return (round(cx - w / 2), round(cy - h), round(cx + w / 2), round(cy))

    def visible_at(self, t: float) -> bool:
        return not any(a <= t <= b for a, b in self.dropout)

    def occluded_at(self, t: float) -> bool:
        return any(a <= t <= b for a, b in self.occluded)


def background_for(width: int, height: int) -> bytearray:
    """A grey gradient with a darker band across the middle.

    Greys only, and every palette colour has three unequal channels, so nothing
    in the background can ever be mistaken for an object. That is what makes a
    false positive in these fixtures traceable to the thing that caused it.
    """
    buf = bytearray(width * height * 3)
    for y in range(height):
        shade = 46 + (y * 52) // max(1, height - 1)
        if height // 3 <= y < (2 * height) // 3:
            shade = min(255, shade + 24)  # the belt / the aisle floor
        row = bytes((shade, shade, shade)) * width
        buf[y * width * 3 : (y + 1) * width * 3] = row
    return buf


def _fill(
    buf: bytearray,
    width: int,
    height: int,
    box: Tuple[int, int, int, int],
    colour: Tuple[int, int, int],
) -> None:
    x1, y1, x2, y2 = box
    x1 = max(0, min(width, x1))
    x2 = max(0, min(width, x2))
    y1 = max(0, min(height, y1))
    y2 = max(0, min(height, y2))
    if x2 <= x1 or y2 <= y1:
        return
    run = bytes(colour) * (x2 - x1)
    for y in range(y1, y2):
        off = (y * width + x1) * 3
        buf[off : off + len(run)] = run


def render_frame(
    *,
    width: int,
    height: int,
    background: bytes,
    objects: Sequence[SceneObject],
    t: float,
    false_blobs: Sequence[Dict] = (),
    noise_pixels: int = 0,
    rng: Optional[random.Random] = None,
) -> bytes:
    buf = bytearray(background)
    for obj in sorted(objects, key=lambda o: o.z):
        if not obj.visible_at(t):
            continue
        box = obj.box_at(t)
        if box is None:
            continue
        colour = PALETTE.get(obj.label)
        if colour is None:
            _fill(buf, width, height, box, OCCLUDER_COLOUR)
            continue
        _fill(buf, width, height, box, colour)
        if obj.occluded_at(t):
            # A hand across the item, a trolley across a person: the bounding
            # box stays the same size and the fill drops, which is exactly the
            # signal `BlobDetector` turns into a lower confidence.
            x1, y1, x2, y2 = box
            cut = y1 + int(round((y2 - y1) * obj.occlusion_fraction))
            _fill(buf, width, height, (x1, y1, x2, cut), OCCLUDER_COLOUR)

    for blob in false_blobs:
        at = float(blob["at_s"])
        frames = int(blob.get("frames", 1))
        step = float(blob.get("step_s", 0.1))
        if at <= t < at + frames * step:
            colour = PALETTE[str(blob["label"])]
            box = tuple(int(v) for v in blob["box"])  # type: ignore[assignment]
            _fill(buf, width, height, box, colour)  # type: ignore[arg-type]

    if noise_pixels and rng is not None:
        # Grey noise only. Sensor noise that could synthesise an object colour
        # would make every measurement below a measurement of the noise.
        limit = width * height
        for _ in range(noise_pixels):
            index = rng.randrange(limit) * 3
            shade = rng.randrange(20, 220)
            buf[index] = shade
            buf[index + 1] = shade
            buf[index + 2] = shade
    return bytes(buf)


def render_scene(
    *,
    camera_id: str,
    width: int,
    height: int,
    fps: float,
    duration_s: float,
    objects: Sequence[SceneObject],
    seed: int,
    false_blobs: Sequence[Dict] = (),
    noise_pixels: int = 0,
    gaps_at_s: Sequence[float] = (),
    t0: float = 0.0,
) -> Iterator[Frame]:
    """Every frame of a scene, in order, as `Frame` objects.

    A generator rather than a list: a sixty-second scene at 320x180 is 100 MB
    of RGB and CI runs on a machine that has other jobs.
    """
    background = bytes(background_for(width, height))
    total = int(round(duration_s * fps))
    gap_frames = {int(round(g * fps)) for g in gaps_at_s}
    for seq in range(total):
        t = seq / fps
        rng = random.Random((seed * 1_000_003) ^ seq)
        data = render_frame(
            width=width,
            height=height,
            background=background,
            objects=objects,
            t=t,
            false_blobs=false_blobs,
            noise_pixels=noise_pixels,
            rng=rng,
        )
        yield Frame(
            camera_id=camera_id,
            seq=seq,
            ts=t0 + t,
            width=width,
            height=height,
            pixel_format=PixelFormat.RGB24,
            data=data,
            gap_before=seq in gap_frames,
        )


def stream_digest(frames: Sequence[Frame]) -> str:
    """SHA-256 over every rendered byte, so determinism is a test, not a hope."""
    digest = hashlib.sha256()
    for frame in frames:
        digest.update(frame.seq.to_bytes(4, "big"))
        digest.update(frame.data)
    return digest.hexdigest()[:32]
