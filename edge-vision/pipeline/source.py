"""Getting frames off a camera the customer already owns.

The install base is the constraint that shapes this file. Veyviz does not sell
the cameras: it is pointed at whatever is already screwed to the wall, which in
practice is a mix of Hikvision, Dahua, CP Plus and a dozen white-label ONVIF
boxes, at resolutions from 720p to 4K, some with a usable substream and some
without. The only thing they all agree on is RTSP.

So ingest is an **ffmpeg subprocess**, not a Python decoding library:

* ffmpeg already knows every quirk of those cameras' H.264/H.265 output, and
  the RK3588's hardware decoder is reached through it (``-hwaccel rkmpp``).
* It is a separate process, so a malformed stream from a camera with a failing
  sensor kills the decoder, not the pipeline. The supervisor restarts it.
* It is LGPL/GPL depending on build, invoked as a **separate program over a
  pipe**, which is the arrangement that keeps its licence off our code. That is
  the same reason the detector is RF-DETR: see `models/rfdetr.py`.

`spawn` is injectable, so everything interesting here -- the argument list, the
frame-boundary arithmetic, the reconnect backoff, the gap marking -- is tested
without ffmpeg installed. What cannot be tested here is whether a particular
camera negotiates RTSP over TCP, and that is honest: it is a site question.
"""

from __future__ import annotations

import subprocess
from typing import Any, Callable, Iterator, List, Optional, Protocol, Sequence

from pipeline.clock import Clock, SystemClock
from pipeline.types import Frame, PixelFormat

__all__ = ["FrameSource", "RtspSource", "ReplaySource", "SourceStats"]


class FrameSource(Protocol):
    """Anything that produces frames for one camera."""

    camera_id: str

    def frames(self) -> Iterator[Frame]:
        """Yield frames until the source is exhausted or `close()` is called."""

    def close(self) -> None: ...


class SourceStats:
    """Counters a health endpoint and the PIPELINE_STATUS event read."""

    __slots__ = ("frames", "bytes", "reconnects", "short_reads", "spawn_failures")

    def __init__(self) -> None:
        self.frames = 0
        self.bytes = 0
        self.reconnects = 0
        self.short_reads = 0
        self.spawn_failures = 0

    def as_dict(self) -> dict:
        return {name: getattr(self, name) for name in self.__slots__}


class ReplaySource:
    """Yields a fixed list of frames. The test and commissioning source.

    Also what a "replay a saved raw capture through the pipeline" tool uses,
    which is how a customer-site false positive gets reproduced on a desk.
    """

    def __init__(self, camera_id: str, frames: Sequence[Frame]):
        self.camera_id = camera_id
        self._frames = list(frames)
        self.closed = False

    def frames(self) -> Iterator[Frame]:
        for frame in self._frames:
            if self.closed:
                return
            yield frame

    def close(self) -> None:
        self.closed = True


class RtspSource:
    """Raw frames from an RTSP URL, via a long-lived ffmpeg process.

    The output size is **forced** with a scale filter rather than discovered.
    Two reasons: the pipeline then knows the frame geometry before the first
    frame arrives (so zones can be validated at config load, not at 3 a.m.),
    and a camera whose resolution is changed in its own web UI does not
    silently invalidate every zone the customer drew.
    """

    def __init__(
        self,
        camera_id: str,
        url: str,
        *,
        width: int = 640,
        height: int = 360,
        fps: int = 10,
        clock: Optional[Clock] = None,
        transport: str = "tcp",
        hwaccel: Optional[str] = None,
        pixel_format: PixelFormat = PixelFormat.RGB24,
        ffmpeg: str = "ffmpeg",
        spawn: Optional[Callable[..., Any]] = None,
        backoff_s: Sequence[float] = (1.0, 2.0, 5.0, 10.0, 30.0),
        max_reconnects: Optional[int] = None,
        stop_after: Optional[int] = None,
    ):
        if width <= 0 or height <= 0:
            raise ValueError("frame size must be positive")
        if pixel_format not in (PixelFormat.RGB24, PixelFormat.BGR24):
            raise ValueError(
                "RtspSource emits packed 24-bit frames; "
                f"{pixel_format.value} needs a different reader"
            )
        if transport not in ("tcp", "udp"):
            raise ValueError(f"unknown RTSP transport {transport!r}")
        self.camera_id = camera_id
        self.url = url
        self.width = width
        self.height = height
        self.fps = fps
        self.clock = clock or SystemClock()
        self.transport = transport
        self.hwaccel = hwaccel
        self.pixel_format = pixel_format
        self.ffmpeg = ffmpeg
        self._spawn = spawn or subprocess.Popen
        self.backoff_s = tuple(backoff_s) or (1.0,)
        #: Lifetime cap on reconnect attempts. `None` -- the production
        #: setting -- means never give up: a camera that has been unplugged
        #: for a week must come back on its own when somebody plugs it in.
        self.max_reconnects = max_reconnects
        #: Stop the generator after this many frames. Used by commissioning
        #: ("grab 50 frames and tell me the geometry") and by the tests.
        self.stop_after = stop_after
        self.stats = SourceStats()
        self._proc: Any = None
        self._closed = False
        self._seq = 0

    @property
    def frame_bytes(self) -> int:
        return self.width * self.height * 3

    def command(self) -> List[str]:
        cmd = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin"]
        if self.hwaccel:
            cmd += ["-hwaccel", self.hwaccel]
        cmd += [
            "-rtsp_transport", self.transport,
            # A camera that stops sending must look like a dead process within
            # seconds, not hang the reader for ffmpeg's default of ~30s.
            "-stimeout", "5000000",
            "-i", self.url,
            "-an",
            "-vf", f"scale={self.width}:{self.height},fps={self.fps}",
            "-pix_fmt", self.pixel_format.value,
            "-f", "rawvideo",
            "-",
        ]
        return cmd

    def frames(self) -> Iterator[Frame]:
        # Two counters, not one. `consecutive` drives the backoff and resets
        # the moment a stream delivers a frame, so a camera that works and
        # drops once an hour always reconnects in a second. `attempts` is the
        # lifetime total and is only bounded in tests and in commissioning --
        # in production a camera that has been unplugged for a week must still
        # come back when it is plugged in.
        consecutive = 0
        attempts = 0
        gap = False
        while not self._closed:
            if not self._start():
                attempts += 1
                consecutive += 1
                if not self._should_retry(attempts):
                    return
                self._wait(consecutive)
                gap = True
                continue
            produced = 0
            for frame in self._read_stream(gap):
                produced += 1
                gap = False
                yield frame
                if self.stop_after is not None and self.stats.frames >= self.stop_after:
                    self.close()
                    return
            self._kill()
            if self._closed:
                return
            # The stream ended: camera rebooted, PoE switch blinked, network
            # dropped. Not an error -- it is Tuesday. Reconnect, and mark the
            # next frame so the tracker knows not to bridge across the gap.
            self.stats.reconnects += 1
            attempts += 1
            consecutive = 1 if produced else consecutive + 1
            if not self._should_retry(attempts):
                return
            self._wait(consecutive)
            gap = True

    def _should_retry(self, attempts: int) -> bool:
        return self.max_reconnects is None or attempts <= self.max_reconnects

    def _wait(self, consecutive: int) -> None:
        index = min(consecutive, len(self.backoff_s)) - 1
        self.clock.sleep(self.backoff_s[max(0, index)])

    def _start(self) -> bool:
        try:
            self._proc = self._spawn(
                self.command(), stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
        except (OSError, ValueError):
            self.stats.spawn_failures += 1
            self._proc = None
            return False
        return self._proc is not None and self._proc.stdout is not None

    def _read_stream(self, gap: bool) -> Iterator[Frame]:
        need = self.frame_bytes
        stdout = self._proc.stdout
        while not self._closed:
            buf = stdout.read(need)
            if buf is None or len(buf) < need:
                # ffmpeg's pipe closed mid-frame. A partial frame is not a
                # dark frame, it is a torn one -- discard rather than decode.
                if buf:
                    self.stats.short_reads += 1
                return
            self._seq += 1
            self.stats.frames += 1
            self.stats.bytes += len(buf)
            yield Frame(
                camera_id=self.camera_id,
                seq=self._seq,
                ts=self.clock.monotonic(),
                width=self.width,
                height=self.height,
                pixel_format=self.pixel_format,
                data=buf,
                gap_before=gap,
            )
            gap = False

    def _kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        for method in ("terminate", "kill"):
            fn = getattr(proc, method, None)
            if fn is None:
                continue
            try:
                fn()
                break
            except OSError:  # pragma: no cover - already dead
                continue
        wait = getattr(proc, "wait", None)
        if wait is not None:
            try:
                wait()
            except Exception:  # noqa: BLE001 - shutdown must not raise
                pass

    def close(self) -> None:
        self._closed = True
        self._kill()
