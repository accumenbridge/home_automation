"""Turning per-frame boxes into subjects with identity.

Why a tracker exists at all: a detector answers "is there a person in this
frame", and every rule a customer actually wants is about a *person*, not a
frame. "Somebody was at the front door for a minute" needs the same subject
recognised across sixty seconds of frames. Without identity the only rule you
can write is "a person is visible", which fires continuously and gets muted.

This is IoU association with greedy matching -- deliberately not a Kalman
filter and deliberately not a re-identification model. On a fixed camera at
5-10 fps a person moves a fraction of their own width between frames, so IoU
carries it, and the failure mode of the simple thing (a new id after a long
occlusion) is one duplicate notification. The failure mode of an appearance
model on an RK3588 is missing the event entirely because the box ran out of
compute.
"""

from __future__ import annotations

from typing import Dict, List, Sequence, Tuple

from pipeline.types import Detection, Track, TrackState, TrackUpdate

__all__ = ["IoUTracker"]


class IoUTracker:
    """Greedy IoU tracker with confirmation and coasting.

    Parameters
    ----------
    iou_threshold:
        Minimum overlap to associate a detection with an existing track.
    min_hits:
        Detections before a track is CONFIRMED. Only confirmed tracks reach the
        rule engine, which is what stops a single-frame false positive on a
        moth from becoming an intruder alert.
    max_age_s:
        How long a track survives unmatched before it is dropped. Seconds, not
        frames, because the same config has to behave the same on a camera
        running 5 fps and one running 15.
    max_tracks:
        Hard cap. A camera pointed at a road at rush hour must not grow an
        unbounded dict on a box with 4 GB of RAM.
    """

    def __init__(
        self,
        *,
        iou_threshold: float = 0.25,
        min_hits: int = 3,
        max_age_s: float = 2.0,
        max_tracks: int = 64,
        path_length: int = 32,
    ):
        if not 0.0 < iou_threshold <= 1.0:
            raise ValueError(f"iou_threshold out of range: {iou_threshold}")
        if min_hits < 1:
            raise ValueError("min_hits must be at least 1")
        self.iou_threshold = iou_threshold
        self.min_hits = min_hits
        self.max_age_s = max_age_s
        self.max_tracks = max_tracks
        self.path_length = path_length
        self._tracks: Dict[int, Track] = {}
        self._next_id = 1

    @property
    def tracks(self) -> List[Track]:
        return list(self._tracks.values())

    def update(
        self, camera_id: str, detections: Sequence[Detection], ts: float
    ) -> TrackUpdate:
        """Associate ``detections`` with existing tracks at time ``ts``."""
        started: List[Track] = []
        ended: List[Track] = []

        # Only ever associate a detection with a track of the same label. A
        # car and a person overlapping in a driveway have a high IoU and are
        # obviously not the same subject; letting a track change its label
        # mid-life would let a rule that watches for people fire on a van.
        pairs: List[Tuple[float, int, int]] = []
        for det_idx, det in enumerate(detections):
            for track_id, track in self._tracks.items():
                if track.label != det.label:
                    continue
                iou = track.box.iou(det.box)
                if iou >= self.iou_threshold:
                    pairs.append((iou, det_idx, track_id))

        pairs.sort(key=lambda p: (-p[0], p[1], p[2]))
        used_dets: set = set()
        used_tracks: set = set()
        for iou, det_idx, track_id in pairs:
            if det_idx in used_dets or track_id in used_tracks:
                continue
            used_dets.add(det_idx)
            used_tracks.add(track_id)
            self._absorb(self._tracks[track_id], detections[det_idx], ts)

        for det_idx, det in enumerate(detections):
            if det_idx in used_dets:
                continue
            if len(self._tracks) >= self.max_tracks:
                # Drop the newest-and-weakest rather than the oldest: an
                # established track is the one a rule is mid-way through
                # timing, and losing it resets a dwell that was about to fire.
                continue
            track = Track(
                track_id=self._next_id,
                camera_id=camera_id,
                label=det.label,
                box=det.box,
                score=det.score,
                first_ts=ts,
                last_ts=ts,
                path=[det.box.foot],
            )
            if self.min_hits <= 1:
                track.state = TrackState.CONFIRMED
            self._next_id += 1
            self._tracks[track.track_id] = track
            started.append(track)
            # A track born on this frame has not missed this frame. Without
            # this it falls straight into the miss loop below and is reported
            # as COASTING on the very frame it was detected, which delays every
            # dwell timer by one frame and reads as a bug in the rule engine.
            used_tracks.add(track.track_id)

        for track_id, track in list(self._tracks.items()):
            if track_id in used_tracks:
                continue
            track.misses += 1
            if track.state is TrackState.CONFIRMED:
                track.state = TrackState.COASTING
            if ts - track.last_ts > self.max_age_s:
                track.state = TrackState.LOST
                ended.append(track)
                del self._tracks[track_id]

        return TrackUpdate(
            ts=ts, active=list(self._tracks.values()), started=started, ended=ended
        )

    def _absorb(self, track: Track, det: Detection, ts: float) -> None:
        track.box = det.box
        # Exponential smoothing on the score only. The box is *not* smoothed:
        # a lagging box is a lagging zone membership, and half a second of lag
        # on a line-crossing rule is a wrong direction.
        track.score = 0.7 * track.score + 0.3 * det.score
        track.last_ts = ts
        track.hits += 1
        track.misses = 0
        track.path.append(det.box.foot)
        if len(track.path) > self.path_length:
            del track.path[: len(track.path) - self.path_length]
        if track.hits >= self.min_hits:
            track.state = TrackState.CONFIRMED

    def reset(self) -> List[Track]:
        """Drop everything. Called when a source reconnects.

        After a stream gap of unknown length, every existing box is stale: the
        subject may have left and been replaced. Continuing a track across that
        gap would let a dwell timer count time nobody was watching, which is
        the one thing a dwell timer must never do.
        """
        dropped = list(self._tracks.values())
        for track in dropped:
            track.state = TrackState.LOST
        self._tracks.clear()
        return dropped
