"""Turning tracked subjects into events a person would want to be told about.

This is the layer that decides *when*, and it is the layer that decides whether
the customer keeps notifications switched on. The three defences against noise
are all here and all deliberate:

1. **Only confirmed tracks arrive.** The pipeline filters; a one-frame ghost
   never reaches a rule.
2. **Dwell fires once per visit.** A person standing in a zone for ten minutes
   is one event, not six hundred. Leaving and coming back re-arms it, because
   that genuinely is a second visit.
3. **A per-rule cooldown** caps the rate when several subjects trip the same
   rule at once -- a family walking to the car should not produce four pushes.

What is *not* here: any decision about severity, sound, or whether a phone
buzzes. `docs/architecture.md` puts that on the hub, and this box does not know
whether the house is armed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Set, Tuple

from pipeline.events import Event, EventKind
from pipeline.geometry import Polygon, Segment, segments_intersect
from pipeline.types import Track, TrackUpdate

__all__ = ["ZoneRule", "LineRule", "RuleEngine", "Rule"]


@dataclass
class _ZoneState:
    entered_ts: float
    dwell_fired: bool = False


@dataclass
class _LineState:
    """The last position of a track that was unambiguously on one side."""

    point: Tuple[float, float]
    side: int


class Rule:
    """Common cooldown bookkeeping. Subclasses implement `evaluate`."""

    def __init__(self, rule_id: str, *, labels: Sequence[str], cooldown_s: float):
        if not rule_id:
            raise ValueError("a rule needs an id")
        if not labels:
            raise ValueError(f"rule {rule_id!r} matches no labels")
        if cooldown_s < 0:
            raise ValueError(f"rule {rule_id!r} has a negative cooldown")
        self.rule_id = rule_id
        self.labels = tuple(labels)
        self.cooldown_s = float(cooldown_s)
        #: Cooldown is per event kind, not per rule. An "entered" event must
        #: not swallow the "dwelled" event forty seconds later -- those are
        #: different things to tell somebody, and the second one is the one
        #: that matters. What the cooldown is for is four people walking up the
        #: same drive producing four identical entries.
        self._last_emit_ts: Dict[str, float] = {}
        self.suppressed = 0

    def matches(self, track: Track) -> bool:
        return track.label in self.labels

    def _cooled(self, key: str, ts: float) -> bool:
        last = self._last_emit_ts.get(key)
        if last is None:
            return True
        return ts - last >= self.cooldown_s

    def _mark(self, key: str, ts: float) -> None:
        self._last_emit_ts[key] = ts

    def evaluate(
        self, camera_id: str, update: TrackUpdate, wall_ts: float
    ) -> List[Event]:  # pragma: no cover - abstract
        raise NotImplementedError

    def forget(self, track_id: int) -> None:
        """Drop per-track state for a track that has ended."""

    def note_gap(self, ts: float) -> None:
        """Told by the pipeline that this camera's stream jumped.

        A no-op for the rules in this module -- a zone or a line loses its
        per-track state through `forget()` when the tracker drops the tracks,
        and that is the whole of what a gap means to them.

        It is not a no-op for `ScanLineRule`, which must *taint* the passes
        that follow: after a gap a returning subject gets a new track id, so
        one item can cross the scan line twice and the correlator would report
        an item nobody took. The hook lives on the base class rather than being
        special-cased in the pipeline so that a rule added later inherits the
        notification instead of quietly never receiving it.
        """


class ZoneRule(Rule):
    """Watches a polygon for entry, dwell and exit.

    ``dwell_s = 0`` means the rule is about entry alone (a driveway line), and
    a positive value means it is about loitering (someone at the front door for
    forty seconds). Both shapes exist in a real install and both are one rule
    type, because a customer thinks of them as "watch this area".

    Membership is decided by the subject's **foot point**, not its centroid --
    see `BBox.foot`.
    """

    def __init__(
        self,
        rule_id: str,
        polygon: Polygon,
        *,
        labels: Sequence[str] = ("person",),
        dwell_s: float = 0.0,
        cooldown_s: float = 30.0,
        min_score: float = 0.0,
        emit_enter: bool = True,
        emit_exit: bool = False,
        record_clip: bool = True,
    ):
        super().__init__(rule_id, labels=labels, cooldown_s=cooldown_s)
        self.polygon = polygon
        self.dwell_s = float(dwell_s)
        self.min_score = float(min_score)
        self.emit_enter = emit_enter
        self.emit_exit = emit_exit
        self.record_clip = record_clip
        self._state: Dict[int, _ZoneState] = {}

    @property
    def zone(self) -> str:
        return self.polygon.name

    def evaluate(
        self, camera_id: str, update: TrackUpdate, wall_ts: float
    ) -> List[Event]:
        events: List[Event] = []
        seen: Set[int] = set()
        for track in update.confirmed:
            if not self.matches(track) or track.score < self.min_score:
                continue
            seen.add(track.track_id)
            inside = self.polygon.contains(track.foot)
            state = self._state.get(track.track_id)

            if inside and state is None:
                self._state[track.track_id] = _ZoneState(entered_ts=update.ts)
                if self.emit_enter:
                    events.append(
                        self._event(
                            EventKind.ZONE_ENTERED, camera_id, track, update.ts, wall_ts
                        )
                    )
            elif inside and state is not None:
                if (
                    self.dwell_s > 0
                    and not state.dwell_fired
                    and update.ts - state.entered_ts >= self.dwell_s
                ):
                    state.dwell_fired = True
                    events.append(
                        self._event(
                            EventKind.ZONE_DWELL,
                            camera_id,
                            track,
                            update.ts,
                            wall_ts,
                            dwell_s=update.ts - state.entered_ts,
                        )
                    )
            elif not inside and state is not None:
                del self._state[track.track_id]
                if self.emit_exit:
                    events.append(
                        self._event(
                            EventKind.ZONE_EXITED,
                            camera_id,
                            track,
                            update.ts,
                            wall_ts,
                            dwell_s=update.ts - state.entered_ts,
                        )
                    )

        # A track that vanished (occluded, walked out of frame, stream gap) is
        # not "still inside". Its state goes with it, so a return is a new
        # visit rather than a dwell timer that kept running while nobody could
        # see the subject.
        for track_id in list(self._state):
            if track_id not in seen:
                del self._state[track_id]
        return self._apply_cooldown(events)

    def _apply_cooldown(self, events: Sequence[Event]) -> List[Event]:
        out: List[Event] = []
        for event in events:
            if self._cooled(event.kind.value, event.ts):
                self._mark(event.kind.value, event.ts)
                out.append(event)
            else:
                self.suppressed += 1
        return out

    def _event(
        self,
        kind: EventKind,
        camera_id: str,
        track: Track,
        ts: float,
        wall_ts: float,
        dwell_s: Optional[float] = None,
    ) -> Event:
        return Event(
            kind=kind,
            camera_id=camera_id,
            ts=ts,
            wall_ts=wall_ts,
            rule_id=self.rule_id,
            track_id=track.track_id,
            label=track.label,
            score=track.score,
            box=track.box,
            zone=self.polygon.name,
            dwell_s=dwell_s,
            detail={"record_clip": self.record_clip},
        )

    def forget(self, track_id: int) -> None:
        self._state.pop(track_id, None)


class LineRule(Rule):
    """Fires when a subject's foot point crosses a directed line.

    Direction is the whole value of this rule over a zone. "Someone came *in*
    through the gate" and "someone went *out*" are different events to a
    customer, and a zone cannot tell them apart. ``direction`` is one of
    ``forward`` (the left side of a->b in image coordinates), ``reverse``, or
    ``any``.
    """

    _DIRECTIONS = {"forward": 1, "reverse": -1, "any": 0}

    def __init__(
        self,
        rule_id: str,
        line: Segment,
        *,
        labels: Sequence[str] = ("person",),
        direction: str = "any",
        cooldown_s: float = 10.0,
        min_score: float = 0.0,
        record_clip: bool = True,
    ):
        super().__init__(rule_id, labels=labels, cooldown_s=cooldown_s)
        if direction not in self._DIRECTIONS:
            raise ValueError(
                f"rule {rule_id!r}: direction must be one of "
                f"{sorted(self._DIRECTIONS)}, got {direction!r}"
            )
        self.line = line
        self.direction = direction
        self.min_score = float(min_score)
        self.record_clip = record_clip
        self._wanted = self._DIRECTIONS[direction]
        self._state: Dict[int, _LineState] = {}

    def evaluate(
        self, camera_id: str, update: TrackUpdate, wall_ts: float
    ) -> List[Event]:
        events: List[Event] = []
        for track in update.confirmed:
            if not self.matches(track) or track.score < self.min_score:
                continue
            foot = track.foot
            side = self.line.side(foot)
            if side == 0:
                # Standing exactly on the line -- a real occurrence, because a
                # customer drags the line onto the gate threshold people walk
                # along. Wait for a frame that is unambiguous rather than
                # guessing a direction.
                continue
            previous = self._state.get(track.track_id)
            self._state[track.track_id] = _LineState(point=foot, side=side)
            if previous is None or previous.side == side:
                continue
            # Compare against the last point that was *definitely* on a side,
            # not against the previous frame: a subject who steps on the line
            # and then off it must still be counted, and comparing consecutive
            # frames loses exactly that crossing.
            if not segments_intersect(previous.point, foot, self.line.a, self.line.b):
                # The infinite line flipped, the segment was not crossed:
                # somebody walked around the end of it.
                continue
            crossed = side
            if self._wanted != 0 and crossed != self._wanted:
                continue
            key = f"{EventKind.LINE_CROSSED.value}:{crossed}"
            if not self._cooled(key, update.ts):
                self.suppressed += 1
                continue
            self._mark(key, update.ts)
            events.append(
                Event(
                    kind=EventKind.LINE_CROSSED,
                    camera_id=camera_id,
                    ts=update.ts,
                    wall_ts=wall_ts,
                    rule_id=self.rule_id,
                    track_id=track.track_id,
                    label=track.label,
                    score=track.score,
                    box=track.box,
                    zone=self.line.name,
                    direction="forward" if crossed > 0 else "reverse",
                    detail={"record_clip": self.record_clip},
                )
            )
        return events

    def forget(self, track_id: int) -> None:
        self._state.pop(track_id, None)


class RuleEngine:
    """Runs every rule for one camera, in a fixed order.

    Order is the declaration order from the config file, and it is stable so
    that two events produced by one frame always arrive in the same sequence.
    The hub de-duplicates on `event_id`; stable ordering is what makes that
    reproducible when a box replays its journal after a restart.
    """

    def __init__(self, rules: Sequence[Rule]):
        ids = [r.rule_id for r in rules]
        duplicates = {i for i in ids if ids.count(i) > 1}
        if duplicates:
            raise ValueError(f"duplicate rule ids: {sorted(duplicates)}")
        self.rules = list(rules)

    def evaluate(
        self, camera_id: str, update: TrackUpdate, wall_ts: float
    ) -> List[Event]:
        events: List[Event] = []
        for rule in self.rules:
            events.extend(rule.evaluate(camera_id, update, wall_ts))
        for track in update.ended:
            for rule in self.rules:
                rule.forget(track.track_id)
        return events

    def labels(self) -> List[str]:
        """Every label any rule cares about -- used to validate the detector."""
        out: Set[str] = set()
        for rule in self.rules:
            out.update(rule.labels)
        return sorted(out)
