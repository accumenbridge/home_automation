"""Pre-roll ring buffer and clip recording.

The clip is the part the customer actually looks at, and the only part that
makes an alert believable. It has one hard requirement: **it must start before
the event**. A clip that begins the instant a rule fires shows a person already
standing at the door and answers nothing about how they got there. So every
frame goes into a ring buffer regardless of whether anything is happening, and
a triggered recording is the buffer plus what follows.

The buffer is bounded in *frames and bytes*, not in seconds alone. On a 4 GB
RK3588 a 1080p RGB frame is 6 MB; ten seconds of pre-roll at 10 fps is 600 MB
and the box is dead. `RingBuffer` therefore evicts on whichever limit binds
first, and reports what it dropped rather than silently shortening the pre-roll
somebody configured.

Encoding is behind `ClipWriter` for the usual reason -- CI has no ffmpeg -- and
because the RK3588's hardware encoder is reached through a different ffmpeg
invocation than a laptop's, and that difference should not be spread through
the pipeline.
"""

from __future__ import annotations

import os
import subprocess
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Deque, Dict, List, Optional, Protocol, Sequence

from pipeline.types import Frame

__all__ = [
    "RingBuffer",
    "ClipWriter",
    "MemoryClipWriter",
    "FfmpegClipWriter",
    "ClipRecorder",
    "ClipResult",
]


class RingBuffer:
    """Recent frames, bounded by duration, count and bytes."""

    def __init__(
        self,
        *,
        seconds: float = 5.0,
        max_frames: int = 150,
        max_bytes: int = 128 * 1024 * 1024,
    ):
        self.seconds = float(seconds)
        self.max_frames = int(max_frames)
        self.max_bytes = int(max_bytes)
        self._frames: Deque[Frame] = deque()
        self._bytes = 0
        #: Frames evicted by the byte/count cap rather than by age. Non-zero
        #: means the configured pre-roll is not the pre-roll being delivered,
        #: and the pipeline reports it as a PIPELINE_STATUS event.
        self.evicted_early = 0

    def __len__(self) -> int:
        return len(self._frames)

    @property
    def nbytes(self) -> int:
        return self._bytes

    def append(self, frame: Frame) -> None:
        self._frames.append(frame)
        self._bytes += frame.nbytes
        cutoff = frame.ts - self.seconds
        while self._frames and self._frames[0].ts < cutoff:
            self._pop()
        while len(self._frames) > self.max_frames or (
            self._bytes > self.max_bytes and len(self._frames) > 1
        ):
            self._pop()
            self.evicted_early += 1

    def _pop(self) -> Frame:
        frame = self._frames.popleft()
        self._bytes -= frame.nbytes
        return frame

    def since(self, ts: float) -> List[Frame]:
        return [f for f in self._frames if f.ts >= ts]

    def snapshot(self) -> List[Frame]:
        return list(self._frames)

    def clear(self) -> None:
        self._frames.clear()
        self._bytes = 0


@dataclass(frozen=True)
class ClipResult:
    clip_id: str
    camera_id: str
    path: str
    start_ts: float
    end_ts: float
    frames: int

    @property
    def duration(self) -> float:
        return self.end_ts - self.start_ts


class ClipWriter(Protocol):
    """Encodes a finished list of frames into a file on the local disk."""

    def write(
        self, clip_id: str, camera_id: str, frames: Sequence[Frame]
    ) -> str: ...


class MemoryClipWriter:
    """Records what it was asked to write, and writes nothing.

    What CI uses. It keeps the frames so a test can assert on the pre-roll
    length -- the property that is hardest to get right and impossible to see
    from a file listing.
    """

    def __init__(self, directory: str = "/dev/null/memory"):
        self.directory = directory
        self.written: List[Dict[str, Any]] = []

    def write(self, clip_id: str, camera_id: str, frames: Sequence[Frame]) -> str:
        self.written.append(
            {"clip_id": clip_id, "camera_id": camera_id, "frames": list(frames)}
        )
        return os.path.join(self.directory, f"{camera_id}-{clip_id}.mp4")


class FfmpegClipWriter:
    """Pipes raw frames into ffmpeg and produces an mp4 on local disk.

    On an RK3588 pass ``encoder="h264_rkmpp"`` to use the hardware encoder;
    ``libx264`` with ``-preset ultrafast`` is the fallback and is what a
    development laptop uses. The process is spawned per clip: a long-lived
    encoder that has to be told about a resolution change is a worse problem
    than a 40 ms spawn on an event that happens a few times a day.

    ``spawn`` is injectable so the argument construction can be tested without
    ffmpeg installed -- which matters, because a wrong ``-pix_fmt`` produces a
    green video that nobody notices until a customer asks for footage.
    """

    def __init__(
        self,
        directory: str,
        *,
        fps: int = 10,
        encoder: str = "libx264",
        crf: int = 26,
        ffmpeg: str = "ffmpeg",
        spawn: Optional[Callable[..., Any]] = None,
    ):
        self.directory = directory
        self.fps = fps
        self.encoder = encoder
        self.crf = crf
        self.ffmpeg = ffmpeg
        self._spawn = spawn or subprocess.Popen
        os.makedirs(directory, exist_ok=True)

    def command(self, path: str, width: int, height: int, pixel_format: str) -> List[str]:
        return [
            self.ffmpeg,
            "-hide_banner",
            "-loglevel", "error",
            "-y",
            "-f", "rawvideo",
            "-pix_fmt", pixel_format,
            "-s", f"{width}x{height}",
            "-r", str(self.fps),
            "-i", "-",
            "-an",
            "-c:v", self.encoder,
            "-crf", str(self.crf),
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            path,
        ]

    def write(self, clip_id: str, camera_id: str, frames: Sequence[Frame]) -> str:
        if not frames:
            raise ValueError(f"clip {clip_id!r} has no frames")
        first = frames[0]
        path = os.path.join(self.directory, f"{camera_id}-{clip_id}.mp4")
        cmd = self.command(
            path, first.width, first.height, first.pixel_format.value
        )
        proc = self._spawn(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            for frame in frames:
                if frame.data:
                    proc.stdin.write(frame.data)
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                proc.stdin.close()
            except (BrokenPipeError, OSError):  # pragma: no cover
                pass
        proc.wait()
        return path


class ClipRecorder:
    """Owns the ring buffer and the in-flight recordings for one camera.

    Coalescing is the interesting behaviour. Two rules firing four seconds
    apart on the same subject produce one clip covering both, not two clips
    that overlap by ninety per cent -- the second trigger extends the first
    recording's tail instead of starting a new file. A customer with 30 GB of
    near-identical clips deletes the app.
    """

    def __init__(
        self,
        writer: ClipWriter,
        *,
        pre_roll_s: float = 5.0,
        post_roll_s: float = 8.0,
        max_clip_s: float = 60.0,
        max_frames: int = 150,
        max_bytes: int = 128 * 1024 * 1024,
    ):
        self.writer = writer
        self.pre_roll_s = float(pre_roll_s)
        self.post_roll_s = float(post_roll_s)
        self.max_clip_s = float(max_clip_s)
        self.buffer = RingBuffer(
            seconds=pre_roll_s, max_frames=max_frames, max_bytes=max_bytes
        )
        self._active: Optional[Dict[str, Any]] = None
        self.clips_written = 0

    @property
    def recording(self) -> bool:
        return self._active is not None

    @property
    def active_clip_id(self) -> Optional[str]:
        return None if self._active is None else self._active["clip_id"]

    def observe(self, frame: Frame) -> Optional[ClipResult]:
        """Feed every frame here, event or no event.

        Returns a `ClipResult` on the frame that completes a recording.
        """
        self.buffer.append(frame)
        if self._active is None:
            return None
        active = self._active
        active["frames"].append(frame)
        over_tail = frame.ts >= active["end_by"]
        over_length = frame.ts - active["start_ts"] >= self.max_clip_s
        if over_tail or over_length:
            return self._finish(frame.ts)
        return None

    def trigger(self, clip_id: str, camera_id: str, ts: float) -> str:
        """Start (or extend) a recording. Returns the clip id in force.

        The returned id is what goes on the event, which is why extension
        returns the *existing* id: the second event points at the clip that
        actually contains it.
        """
        if self._active is not None:
            self._active["end_by"] = max(
                self._active["end_by"], ts + self.post_roll_s
            )
            self._active["triggers"] += 1
            return self._active["clip_id"]
        pre = self.buffer.since(ts - self.pre_roll_s)
        self._active = {
            "clip_id": clip_id,
            "camera_id": camera_id,
            "start_ts": pre[0].ts if pre else ts,
            "trigger_ts": ts,
            "end_by": ts + self.post_roll_s,
            "frames": list(pre),
            "triggers": 1,
        }
        return clip_id

    def flush(self, ts: Optional[float] = None) -> Optional[ClipResult]:
        """Finish any in-flight recording now. Called at shutdown.

        A clip that was mid-recording when the process stopped is still worth
        having -- an incident that ends with the box being switched off is
        precisely the incident somebody wants the footage for.
        """
        if self._active is None:
            return None
        return self._finish(ts if ts is not None else self._active["end_by"])

    def _finish(self, ts: float) -> ClipResult:
        active = self._active
        assert active is not None
        self._active = None
        frames = active["frames"]
        path = self.writer.write(active["clip_id"], active["camera_id"], frames)
        self.clips_written += 1
        return ClipResult(
            clip_id=active["clip_id"],
            camera_id=active["camera_id"],
            path=path,
            start_ts=active["start_ts"],
            end_ts=ts,
            frames=len(frames),
        )
