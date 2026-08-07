"""The five-second clip, cut out of the past.

A non-scan is not decided when it happens. The item crosses the belt, and then
the basket runs on for another twenty seconds, and then the till exports the
transaction, and only *then* can anything say whether that item was ever rung.
By the time the incident exists, the footage that proves it is thirty seconds
old.

`pipeline/clips.py`'s `ClipRecorder` cannot do this. It is built for the
opposite shape -- a rule fires, and the recording runs forward from a fixed
pre-roll -- which is right for "somebody is at the front door" and wrong here.
Triggering it on every item pass instead would mean recording every basket in
the shop all day, which on a four-camera RK3588 is the whole disk by Thursday.

So this module keeps a *long* ring buffer and cuts an exact window out of it on
demand. It reuses `RingBuffer` and the `ClipWriter` protocol from
`pipeline/clips.py` rather than reimplementing either: the byte and frame caps
that stop a 4 GB box dying are already solved there, and a second copy of that
arithmetic would be a second place for it to be wrong.

**A short clip says it is short.** If the requested window reaches back further
than the buffer still holds, `RetroClip.truncated` is `True` and the actual
span is reported. A clip labelled "5 s around the pass" that silently contains
1.2 s starting after the item had already gone is worse than no clip: a manager
watches it, sees nothing, and concludes the *system* is wrong rather than that
the buffer was short.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from pipeline.clips import ClipWriter, RingBuffer
from pipeline.types import Frame

__all__ = ["RetroClip", "RetroClipper"]


@dataclass(frozen=True)
class RetroClip:
    """A finished cut, and an honest description of what is in it."""

    clip_id: str
    camera_id: str
    path: str
    #: What the caller asked for.
    requested_start_ts: float
    requested_end_ts: float
    #: What the buffer actually held.
    start_ts: float
    end_ts: float
    frames: int
    #: The buffer no longer reached back to `requested_start_ts`, or had not
    #: yet reached forward to `requested_end_ts`.
    truncated: bool

    @property
    def duration(self) -> float:
        return self.end_ts - self.start_ts

    @property
    def requested_duration(self) -> float:
        return self.requested_end_ts - self.requested_start_ts

    def to_detail(self) -> dict:
        detail = {
            "clip_id": self.clip_id,
            "clip_path": self.path,
            "clip_frames": self.frames,
            "clip_duration_s": round(self.duration, 2),
            "clip_requested_s": round(self.requested_duration, 2),
        }
        if self.truncated:
            detail["clip_truncated"] = True
            detail["clip_truncated_reason"] = (
                "the retrospective buffer no longer held the whole requested "
                "window; the clip is what survived, not what was asked for"
            )
        return detail


class RetroClipper:
    """A long ring buffer that can be cut anywhere inside itself.

    ``buffer_s`` has to cover the worst case the correlator can present, which
    is ``basket_tail_s + clip_post_s`` after an item crossed, plus whatever the
    POS export takes to arrive. `NonScanTuning.validate()` refuses a
    configuration where it does not, so this class never has to guess whether
    the site meant it.
    """

    def __init__(
        self,
        writer: ClipWriter,
        *,
        buffer_s: float = 90.0,
        max_frames: int = 1200,
        max_bytes: int = 192 * 1024 * 1024,
    ):
        if buffer_s <= 0:
            raise ValueError("a retrospective buffer needs a positive duration")
        self.writer = writer
        self.buffer = RingBuffer(
            seconds=buffer_s, max_frames=max_frames, max_bytes=max_bytes
        )
        self.clips_written = 0
        #: Cuts that could not be served at all, because every frame in the
        #: window had already been evicted. Counted, because a box where this
        #: is non-zero is a box whose incidents arrive without evidence and
        #: that is a support call, not a log line.
        self.cuts_missed = 0

    @property
    def seconds_held(self) -> float:
        frames = self.buffer.snapshot()
        if len(frames) < 2:
            return 0.0
        return frames[-1].ts - frames[0].ts

    def observe(self, frame: Frame) -> None:
        """Every frame, event or no event. Cheap: an append and an eviction."""
        self.buffer.append(frame)

    def cut(
        self, clip_id: str, camera_id: str, start_ts: float, end_ts: float
    ) -> Optional[RetroClip]:
        """Write the frames in ``[start_ts, end_ts]``, or `None` if there are none."""
        if end_ts < start_ts:
            raise ValueError(
                f"clip {clip_id!r}: end_ts {end_ts} is before start_ts {start_ts}"
            )
        window: List[Frame] = [
            f for f in self.buffer.snapshot() if start_ts <= f.ts <= end_ts
        ]
        if not window:
            self.cuts_missed += 1
            return None
        path = self.writer.write(clip_id, camera_id, window)
        self.clips_written += 1
        actual_start = window[0].ts
        actual_end = window[-1].ts
        # A tenth of a frame interval of slack: asking for a window that starts
        # 3 ms before the nearest frame is not a truncated clip, it is a
        # timestamp landing between two frames.
        slack = self._frame_interval() * 0.6
        truncated = (
            actual_start > start_ts + slack or actual_end < end_ts - slack
        )
        return RetroClip(
            clip_id=clip_id,
            camera_id=camera_id,
            path=path,
            requested_start_ts=start_ts,
            requested_end_ts=end_ts,
            start_ts=actual_start,
            end_ts=actual_end,
            frames=len(window),
            truncated=truncated,
        )

    def _frame_interval(self) -> float:
        frames = self.buffer.snapshot()
        if len(frames) < 2:
            return 0.0
        span = frames[-1].ts - frames[0].ts
        if span <= 0:  # pragma: no cover - identical timestamps
            return 0.0
        return span / (len(frames) - 1)
