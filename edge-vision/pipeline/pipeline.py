"""RTSP -> decode -> detect -> track -> rule -> event -> clip, wired together.

One `CameraPipeline` per camera, driven by one thread. That is not a
simplification to be fixed later: a box with four cameras runs four of these,
and keeping each one single-threaded means the only shared state is the event
sink, which is the one place a lock is cheap and obvious.

**Order inside a frame matters and is fixed:**

1. the frame enters the ring buffer *first*, so a rule that fires on this very
   frame gets a clip whose pre-roll includes it;
2. detection runs (or is skipped by `detect_every`);
3. tracking, then rules;
4. an event that wants a clip triggers the recorder and is stamped with the
   clip id *before* it is emitted -- so the hub never receives an alert whose
   clip reference it has to wait for.

A finished clip is a second event (`CLIP_READY`) rather than a mutation of the
first. Nothing downstream has to hold an event open waiting for footage, and a
hub that missed the first event still learns the clip exists.
"""

from __future__ import annotations

import dataclasses
from typing import Dict, List, Optional, Sequence

from models.base import Detector, DetectorUnavailable
from pipeline.clips import ClipRecorder, ClipResult
from pipeline.clock import Clock, SystemClock
from pipeline.events import Event, EventKind, EventSink, MemorySink
from pipeline.rules import Rule, RuleEngine
from pipeline.source import FrameSource
from pipeline.tracker import IoUTracker
from pipeline.types import Detection, Frame, TrackUpdate

__all__ = ["CameraPipeline", "PipelineObserver", "PipelineStats"]


class PipelineObserver:
    """Something downstream of the rules that has to see every frame.

    The non-scan correlator is the reason this exists. It is deliberately *not*
    a `Rule`: a rule turns tracks into events on one camera, and a correlator
    joins one till's passes against that till's POS export, which is a
    different clock, a different source and a different lifetime. But it does
    need two things from the frame loop, and getting either of them wrong
    produces a confident false accusation:

    * **the stream gaps**, because a re-acquired track after a gap can cross
      the scan line a second time and be counted as a second item;
    * **the passes the scan line produced this frame**, in order, so a basket
      is judged against the items that actually crossed during it.

    Both hooks default to nothing, so an observer that only cares about one of
    them says so by overriding one method.
    """

    def on_frame(
        self, camera_id: str, frame: Frame, wall_ts: float
    ) -> Sequence[Event]:
        """After the rules have run on this frame.

        Anything returned is emitted through the pipeline's sink in the same
        batch as the rules' own events, so an incident decided on this frame is
        journalled before the next frame is read.
        """
        return ()

    def on_stream_gap(self, camera_id: str, frame: Frame, wall_ts: float) -> None:
        """Before anything else on the first frame after a gap."""


class PipelineStats:
    """Counters for a health endpoint. Cheap enough to update every frame."""

    __slots__ = (
        "frames",
        "inferences",
        "detections",
        "tracks_started",
        "events",
        "clips",
        "gaps",
    )

    def __init__(self) -> None:
        for name in self.__slots__:
            setattr(self, name, 0)

    def as_dict(self) -> Dict[str, int]:
        return {name: getattr(self, name) for name in self.__slots__}


class CameraPipeline:
    """Everything one camera needs, and nothing about any other camera."""

    def __init__(
        self,
        camera_id: str,
        *,
        detector: Detector,
        rules: Sequence[Rule],
        sink: Optional[EventSink] = None,
        recorder: Optional[ClipRecorder] = None,
        tracker: Optional[IoUTracker] = None,
        clock: Optional[Clock] = None,
        detect_every: int = 1,
        emit_object_seen: bool = False,
        observers: Sequence[PipelineObserver] = (),
    ):
        if detect_every < 1:
            raise ValueError("detect_every must be at least 1")
        self.camera_id = camera_id
        self.detector = detector
        self.engine = RuleEngine(rules)
        self.observers: List[PipelineObserver] = list(observers)
        #: The till lane, when `pipeline.build.build_camera` attached one. It is
        #: also in `observers`; this is the named handle the POS feed needs in
        #: order to push baskets in, and `None` on a camera that watches no till.
        #: Typed loosely because `pipeline.till` imports this module, not the
        #: other way round -- the frame loop must not depend on the retail rules.
        self.till: Optional[PipelineObserver] = None
        self.sink = sink if sink is not None else MemorySink()
        self.recorder = recorder
        self.tracker = tracker or IoUTracker()
        self.clock = clock or SystemClock()
        self.detect_every = detect_every
        self.emit_object_seen = emit_object_seen
        self.stats = PipelineStats()
        self._started = False
        self._last_detections: List[Detection] = []
        self._reported_eviction = False

        # Fail at build time, not at the first person: a rule watching for a
        # label the model cannot emit is silently dead otherwise.
        wanted = set(self.engine.labels())
        available = set(detector.spec.labels)
        missing = sorted(wanted - available)
        if missing:
            raise ValueError(
                f"camera {camera_id!r}: rules watch for {missing}, which "
                f"detector {detector.spec.name!r} cannot emit "
                f"(it knows {sorted(available)})"
            )

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        """Load the detector. Raises `DetectorUnavailable` if it cannot run."""
        if self._started:
            return
        self.detector.load()
        self._started = True

    def stop(self) -> List[Event]:
        """Flush an in-flight clip and release the detector."""
        events: List[Event] = []
        if self.recorder is not None:
            result = self.recorder.flush()
            if result is not None:
                events.append(self._clip_event(result))
        for event in events:
            self.sink.emit(event)
        self.detector.close()
        self._started = False
        return events

    # -- per frame ---------------------------------------------------------

    def process(self, frame: Frame) -> List[Event]:
        """Run one frame through every stage. Returns the events emitted."""
        if not self._started:
            raise DetectorUnavailable(
                f"camera {self.camera_id!r}: process() before start()"
            )
        if frame.camera_id != self.camera_id:
            raise ValueError(
                f"camera {self.camera_id!r} got a frame from {frame.camera_id!r}"
            )
        self.stats.frames += 1
        events: List[Event] = []
        wall = self.clock.wall()

        if frame.gap_before:
            # See IoUTracker.reset: a track cannot survive an unknown gap.
            self.stats.gaps += 1
            dropped = self.tracker.reset()
            for track in dropped:
                for rule in self.engine.rules:
                    rule.forget(track.track_id)
            # Dropping the tracks is not the whole of what a gap means. A rule
            # that counts things -- the till's scan line -- has to know that
            # the next few passes may be the second half of one item's track,
            # and everything downstream of the rules has to know too. Missing
            # this is not a missed event, it is an invented one.
            for rule in self.engine.rules:
                rule.note_gap(frame.ts)
            for observer in self.observers:
                observer.on_stream_gap(self.camera_id, frame, wall)
            events.append(
                Event(
                    kind=EventKind.PIPELINE_STATUS,
                    camera_id=self.camera_id,
                    ts=frame.ts,
                    wall_ts=wall,
                    detail={"stream_gap": True, "tracks_dropped": len(dropped)},
                )
            )

        finished = self.recorder.observe(frame) if self.recorder is not None else None
        if finished is not None:
            events.append(self._clip_event(finished))

        if frame.seq % self.detect_every == 0:
            detections = self.detector.detect(frame)
            self.stats.inferences += 1
            self._last_detections = list(detections)
            self.stats.detections += len(detections)
            update = self.tracker.update(self.camera_id, detections, frame.ts)
            self.stats.tracks_started += len(update.started)
            events.extend(self._rule_events(update, wall))

        if self.recorder is not None and not self._reported_eviction:
            if self.recorder.buffer.evicted_early:
                self._reported_eviction = True
                events.append(
                    Event(
                        kind=EventKind.PIPELINE_STATUS,
                        camera_id=self.camera_id,
                        ts=frame.ts,
                        wall_ts=wall,
                        detail={
                            "pre_roll_truncated": True,
                            "reason": "ring buffer hit its frame or byte cap; "
                            "the configured pre-roll is longer than this box "
                            "can hold at this resolution",
                        },
                    )
                )

        # Observers run before the sink so that a correlator which turns this
        # frame's passes into an incident can emit it in the same batch.
        for observer in self.observers:
            events.extend(observer.on_frame(self.camera_id, frame, wall))

        for event in events:
            self.sink.emit(event)
        self.stats.events += len(events)
        return events

    def _rule_events(self, update: TrackUpdate, wall: float) -> List[Event]:
        events: List[Event] = []
        if self.emit_object_seen:
            for track in update.started:
                events.append(
                    Event(
                        kind=EventKind.OBJECT_SEEN,
                        camera_id=self.camera_id,
                        ts=update.ts,
                        wall_ts=wall,
                        track_id=track.track_id,
                        label=track.label,
                        score=track.score,
                        box=track.box,
                    )
                )
        for event in self.engine.evaluate(self.camera_id, update, wall):
            events.append(self._with_clip(event))
        return events

    def _with_clip(self, event: Event) -> Event:
        """Trigger a recording for an event that asked for one, and stamp it."""
        if self.recorder is None or not event.detail.get("record_clip", False):
            return event
        clip_id = self.recorder.trigger(
            f"c{event.event_id[:12]}", self.camera_id, event.ts
        )
        return dataclasses.replace(event, clip_id=clip_id)

    def _clip_event(self, result: ClipResult) -> Event:
        self.stats.clips += 1
        return Event(
            kind=EventKind.CLIP_READY,
            camera_id=self.camera_id,
            ts=result.end_ts,
            wall_ts=self.clock.wall(),
            clip_id=result.clip_id,
            clip_path=result.path,
            detail={
                "frames": result.frames,
                "duration_s": round(result.duration, 2),
                "start_ts": round(result.start_ts, 3),
            },
        )

    # -- driving -----------------------------------------------------------

    def run(self, source: FrameSource) -> PipelineStats:
        """Consume a source to exhaustion. The production main loop.

        Exceptions from a *frame* are not caught here on purpose: a detector
        that has started raising is a broken box, and a pipeline that swallows
        that carries on reporting nothing while the customer believes they are
        watched. The supervisor restarts the process and the restart is visible.
        """
        self.start()
        try:
            for frame in source.frames():
                self.process(frame)
        finally:
            self.stop()
            source.close()
        return self.stats
