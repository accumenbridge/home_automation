"""Footfall, queue length, shelf gaps, PPE, after-hours, attendance.

Six rules, one file, because they share one shape: they all turn confirmed
tracks into something a shop owner would pay for, and they all have the same
two failure modes to defend against -- firing on nothing, and *not* firing
while looking healthy.

Each rule below states the case it deliberately refuses to judge. That is the
part worth reading. A rule that answers every frame is easy to write and is the
reason customers mute notifications; a rule that abstains, counts its
abstentions and says why is one a support engineer can actually debug six
months later from a shop in another district.

WHAT NEEDS A MODEL THAT IS NOT IN THIS REPOSITORY
-------------------------------------------------
Two of these depend on a model that cannot be shipped or run here, and both say
so in code rather than in a comment:

* **Shelf gaps** need a gap/void classifier. `ShelfGapRule` consumes a
  ``shelf_gap`` label from whatever detector is configured; there is no such
  head in RF-DETR's COCO classes, so a real deployment trains one. Until it
  exists the rule is exercised against fixtures and is not claimed to work.
* **Attendance by face** needs face detection, alignment and an embedding
  model, plus a per-site gallery of consenting staff. None of that is here.
  `IdentityMatcher` is the plug, `NullIdentityMatcher` is what a box without a
  face model actually gets, and the rule's behaviour with it is to record every
  punch as *unidentified* -- a row a human resolves, never a guess at a name.
  Guessing is the failure that docks the wrong person's pay.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Protocol, Sequence, Set, Tuple

from pipeline.events import Event
from pipeline.geometry import Polygon, Segment, segments_intersect
from pipeline.rules.zones import Rule
from pipeline.rules.kinds import RetailEventKind
from pipeline.rules.tuning import (
    AfterHoursTuning,
    AttendanceTuning,
    FootfallTuning,
    PpeTuning,
    QueueTuning,
    ShelfTuning,
)
from pipeline.types import BBox, Track, TrackUpdate

__all__ = [
    "FootfallCrossing",
    "FootfallBucket",
    "FootfallRule",
    "QueueRule",
    "ShelfGapRule",
    "PpeRule",
    "AfterHoursRule",
    "AttendancePunch",
    "AttendanceRule",
    "IdentityMatch",
    "IdentityMatcher",
    "NullIdentityMatcher",
    "local_minutes",
]


# ==========================================================================
# Shared line-crossing bookkeeping
# ==========================================================================


@dataclass
class _Side:
    point: Tuple[float, float]
    side: int
    last_cross_ts: float = float("-inf")


class _LineWatcher:
    """The crossing state machine `FootfallRule` and `AttendanceRule` share.

    Kept out of both so the two cannot drift apart. A door line and a staff
    door line are the same geometry problem, and the day one of them gains a
    fix for a subject stepping onto the line, both should have it.
    """

    def __init__(self, line: Segment, *, lockout_s: float):
        self.line = line
        self.lockout_s = float(lockout_s)
        self._state: Dict[int, _Side] = {}
        self.lockout_suppressed = 0

    def crossing(self, track: Track, ts: float) -> Optional[int]:
        foot = track.foot
        side = self.line.side(foot)
        if side == 0:
            return None
        previous = self._state.get(track.track_id)
        last = float("-inf") if previous is None else previous.last_cross_ts
        if previous is None or previous.side == side:
            self._state[track.track_id] = _Side(foot, side, last)
            return None
        crossed = segments_intersect(previous.point, foot, self.line.a, self.line.b)
        self._state[track.track_id] = _Side(foot, side, last)
        if not crossed:
            return None
        if ts - last < self.lockout_s:
            self.lockout_suppressed += 1
            return None
        self._state[track.track_id].last_cross_ts = ts
        return side

    def forget(self, track_id: int) -> None:
        self._state.pop(track_id, None)


# ==========================================================================
# Footfall
# ==========================================================================


@dataclass(frozen=True)
class FootfallCrossing:
    ts: float
    wall_ts: float
    track_id: int
    direction: str  # "in" | "out"
    confidence: float


@dataclass(frozen=True)
class FootfallBucket:
    """Matches `FootfallBucket` in `app/src/business/types.ts`."""

    started_at: float
    duration_s: float
    entered: int
    exited: int
    occupancy: int

    def to_dict(self, site_id: str) -> Dict[str, object]:
        return {
            "siteId": site_id,
            "startedAt": round(self.started_at * 1000.0),
            "durationMs": round(self.duration_s * 1000.0),
            "entered": self.entered,
            "exited": self.exited,
            "occupancy": self.occupancy,
        }


class FootfallRule(Rule):
    """Counts people through a door, in both directions.

    **The refusal:** occupancy is floored at zero and the flooring is
    *recorded*. A door camera that misses one exit under-counts forever, and an
    occupancy figure that has silently gone negative and been clamped is a
    figure that has been wrong since breakfast. `floored` being non-zero is the
    signal that this camera's line is in the wrong place or its frame rate is
    too low, and the health report says so instead of the dashboard quietly
    reading "3 people in the shop" all night.
    """

    def __init__(
        self,
        rule_id: str,
        line: Segment,
        tuning: FootfallTuning,
        *,
        labels: Sequence[str] = ("person",),
    ):
        tuning.validate(f"{rule_id}.footfall")
        super().__init__(rule_id, labels=labels, cooldown_s=0.0)
        self.line = line
        self.tuning = tuning
        self._watch = _LineWatcher(line, lockout_s=tuning.repeat_lockout_s)
        self._inward = 1 if tuning.inward == "forward" else -1
        self.crossings: List[FootfallCrossing] = []
        self.entered = 0
        self.exited = 0
        #: Times occupancy would have gone negative. See the class docstring.
        self.floored = 0

    @property
    def occupancy(self) -> int:
        return max(0, self.entered - self.exited)

    def evaluate(
        self, camera_id: str, update: TrackUpdate, wall_ts: float
    ) -> List[Event]:
        events: List[Event] = []
        for track in update.confirmed:
            if not self.matches(track) or track.score < self.tuning.min_confidence:
                continue
            side = self._watch.crossing(track, update.ts)
            if side is None:
                continue
            direction = "in" if side == self._inward else "out"
            if direction == "in":
                self.entered += 1
            else:
                if self.entered - self.exited <= 0:
                    self.floored += 1
                self.exited += 1
            crossing = FootfallCrossing(
                ts=update.ts,
                wall_ts=wall_ts,
                track_id=track.track_id,
                direction=direction,
                confidence=round(track.score, 4),
            )
            self.crossings.append(crossing)
            events.append(
                Event(
                    kind=RetailEventKind.FOOTFALL_CROSSED,
                    camera_id=camera_id,
                    ts=update.ts,
                    wall_ts=wall_ts,
                    rule_id=self.rule_id,
                    track_id=track.track_id,
                    label=track.label,
                    score=track.score,
                    box=track.box,
                    zone=self.line.name,
                    direction=direction,
                    detail={
                        "occupancy": self.occupancy,
                        "record_clip": False,
                    },
                )
            )
        return events

    def buckets(self, *, origin_wall: Optional[float] = None) -> List[FootfallBucket]:
        """Crossings aggregated into fixed windows, running occupancy at each end."""
        if not self.crossings:
            return []
        width = self.tuning.bucket_s
        start = origin_wall
        if start is None:
            first = self.crossings[0].wall_ts
            start = first - (first % width)
        out: List[FootfallBucket] = []
        occupancy = 0
        index = 0
        ordered = sorted(self.crossings, key=lambda c: c.wall_ts)
        last = ordered[-1].wall_ts
        edge = start
        while edge <= last:
            entered = exited = 0
            while index < len(ordered) and ordered[index].wall_ts < edge + width:
                if ordered[index].direction == "in":
                    entered += 1
                else:
                    exited += 1
                index += 1
            occupancy = max(0, occupancy + entered - exited)
            out.append(
                FootfallBucket(
                    started_at=edge,
                    duration_s=width,
                    entered=entered,
                    exited=exited,
                    occupancy=occupancy,
                )
            )
            edge += width
        return out

    def forget(self, track_id: int) -> None:
        self._watch.forget(track_id)


# ==========================================================================
# Queue length
# ==========================================================================


class QueueRule(Rule):
    """How many people are standing in the queue zone, and for how long.

    **The refusal:** the wait estimate. ``service_s`` is seconds per customer
    and it has to be *measured at this site*; with it absent the rule reports
    the length and leaves ``wait_s`` as `None`. A queue screen that says
    "about 7 minutes" from a number nobody measured is a promise the shop
    breaks in front of the customer standing in it.

    Hysteresis is the other half. Alerting at four and clearing at four gives
    one message per frame while the queue hovers, which is how a manager turns
    the feature off in its first hour.
    """

    def __init__(
        self,
        rule_id: str,
        polygon: Polygon,
        tuning: QueueTuning,
        *,
        labels: Sequence[str] = ("person",),
    ):
        tuning.validate(f"{rule_id}.queue")
        super().__init__(rule_id, labels=labels, cooldown_s=tuning.cooldown_s)
        self.polygon = polygon
        self.tuning = tuning
        self.longest = 0
        self.active = False
        self._above_since: Optional[float] = None
        self._below_since: Optional[float] = None

    def length(self, update: TrackUpdate) -> int:
        return sum(
            1
            for t in update.confirmed
            if self.matches(t)
            and t.score >= self.tuning.min_confidence
            and self.polygon.contains(t.foot)
        )

    def wait_s(self, length: int) -> Optional[float]:
        if self.tuning.service_s is None:
            return None
        return round(length * self.tuning.service_s, 1)

    def evaluate(
        self, camera_id: str, update: TrackUpdate, wall_ts: float
    ) -> List[Event]:
        n = self.length(update)
        self.longest = max(self.longest, n)
        t = self.tuning
        events: List[Event] = []

        if n >= t.threshold:
            self._below_since = None
            if self._above_since is None:
                self._above_since = update.ts
            elif (
                not self.active
                and update.ts - self._above_since >= t.sustain_s
                and self._cooled(RetailEventKind.QUEUE_LONG.value, update.ts)
            ):
                self._mark(RetailEventKind.QUEUE_LONG.value, update.ts)
                self.active = True
                events.append(self._event(RetailEventKind.QUEUE_LONG, camera_id, update, wall_ts, n))
        elif n <= t.release_below:
            self._above_since = None
            if self._below_since is None:
                self._below_since = update.ts
            elif self.active and update.ts - self._below_since >= t.release_s:
                self.active = False
                events.append(
                    self._event(
                        RetailEventKind.QUEUE_CLEARED, camera_id, update, wall_ts, n
                    )
                )
        else:
            # In the dead band between release_below and threshold: neither
            # timer runs, which is what makes the hysteresis actually hold.
            self._above_since = None
            self._below_since = None
        return events

    def _event(
        self,
        kind: RetailEventKind,
        camera_id: str,
        update: TrackUpdate,
        wall_ts: float,
        length: int,
    ) -> Event:
        detail: Dict[str, object] = {
            "queue_length": length,
            "threshold": self.tuning.threshold,
            "record_clip": False,
        }
        wait = self.wait_s(length)
        if wait is None:
            detail["wait_s"] = None
            detail["wait_basis"] = (
                "unmeasured: no service_s for this site, so no wait is claimed"
            )
        else:
            detail["wait_s"] = wait
            detail["wait_basis"] = f"{self.tuning.service_s:g}s per customer, measured"
        return Event(
            kind=kind,
            camera_id=camera_id,
            ts=update.ts,
            wall_ts=wall_ts,
            rule_id=self.rule_id,
            zone=self.polygon.name,
            detail=detail,
        )


# ==========================================================================
# Shelf gaps
# ==========================================================================


class ShelfGapRule(Rule):
    """A shelf face that has been showing a hole for long enough to matter.

    **The refusal:** a shopper standing at the shelf. The camera cannot see
    whether the gap is still there, so the rule abstains -- and abstention
    *pauses* the persist timer rather than resetting it. Resetting would mean a
    busy aisle never reports a gap at all, which is the aisle where it matters;
    counting through the occlusion would mean reporting a gap that the shopper
    was in the middle of filling from the trolley.
    """

    def __init__(
        self,
        rule_id: str,
        polygon: Polygon,
        tuning: ShelfTuning,
        *,
        labels: Sequence[str] = ("shelf_gap",),
        occluder_labels: Sequence[str] = ("person",),
    ):
        tuning.validate(f"{rule_id}.shelf")
        super().__init__(rule_id, labels=labels, cooldown_s=tuning.cooldown_s)
        self.polygon = polygon
        self.tuning = tuning
        self.occluder_labels = tuple(occluder_labels)
        self.gap_open = False
        self.occluded_frames = 0
        self._accumulated = 0.0
        self._last_ts: Optional[float] = None
        self._absent_since: Optional[float] = None

    def _occluded(self, update: TrackUpdate) -> bool:
        for track in update.confirmed:
            if track.label not in self.occluder_labels:
                continue
            if self.polygon.contains(track.foot) or self.polygon.contains(
                track.box.centre
            ):
                return True
        return False

    def evaluate(
        self, camera_id: str, update: TrackUpdate, wall_ts: float
    ) -> List[Event]:
        dt = 0.0 if self._last_ts is None else max(0.0, update.ts - self._last_ts)
        self._last_ts = update.ts
        t = self.tuning

        if t.ignore_while_occluded and self._occluded(update):
            self.occluded_frames += 1
            # The absence clock starts when the *occlusion* ends, not when the
            # gap was last seen. Without this line a five-second occlusion
            # counts as five seconds of absence and resets the persist timer
            # the instant the shopper walks away -- which is the exact bug this
            # rule's abstention was written to avoid, reintroduced through the
            # back door.
            self._absent_since = None
            return []

        gaps = [
            g
            for g in update.confirmed
            if self.matches(g)
            and g.score >= t.min_confidence
            and self.polygon.contains(g.box.centre)
        ]
        events: List[Event] = []
        if gaps:
            self._absent_since = None
            self._accumulated += dt
            if (
                not self.gap_open
                and self._accumulated >= t.persist_s
                and self._cooled(RetailEventKind.SHELF_GAP.value, update.ts)
            ):
                self._mark(RetailEventKind.SHELF_GAP.value, update.ts)
                self.gap_open = True
                events.append(
                    Event(
                        kind=RetailEventKind.SHELF_GAP,
                        camera_id=camera_id,
                        ts=update.ts,
                        wall_ts=wall_ts,
                        rule_id=self.rule_id,
                        zone=self.polygon.name,
                        label=gaps[0].label,
                        score=max(g.score for g in gaps),
                        box=gaps[0].box,
                        dwell_s=round(self._accumulated, 2),
                        detail={
                            "gaps": len(gaps),
                            "persisted_s": round(self._accumulated, 2),
                            "occluded_frames": self.occluded_frames,
                            "record_clip": False,
                        },
                    )
                )
        else:
            # A gap that blinks out for a frame or two has not been restocked;
            # it has been stood in front of, or the detector flickered. Only a
            # sustained absence resets the timer, and only a sustained absence
            # is a restock.
            if self._absent_since is None:
                self._absent_since = update.ts
            if update.ts - self._absent_since < t.vanish_grace_s:
                return []
            self._accumulated = 0.0
            if self.gap_open:
                self.gap_open = False
                events.append(
                    Event(
                        kind=RetailEventKind.SHELF_RESTOCKED,
                        camera_id=camera_id,
                        ts=update.ts,
                        wall_ts=wall_ts,
                        rule_id=self.rule_id,
                        zone=self.polygon.name,
                        detail={"record_clip": False},
                    )
                )
        return events


# ==========================================================================
# PPE
# ==========================================================================


class PpeRule(Rule):
    """Everybody in this zone must be wearing the listed equipment.

    **The refusal:** a person the camera cannot see all of. A worker whose box
    touches the frame edge may be wearing a vest that is out of shot, and a
    partly-visible person is exactly what a doorway camera produces all day. The
    rule abstains and counts it (`abstained`), because the alternative is a
    violation report against the shift supervisor every time they walk past the
    edge of frame -- and after the third one, nobody reads any of them.

    Grace is the other half: somebody who has just walked in and is still
    fastening a helmet strap is not a violation, they are a person putting on a
    helmet. `grace_s` runs from the moment they enter the zone.
    """

    def __init__(
        self,
        rule_id: str,
        polygon: Polygon,
        tuning: PpeTuning,
        *,
        labels: Sequence[str] = ("person",),
        frame_size: Tuple[int, int] = (640, 360),
    ):
        tuning.validate(f"{rule_id}.ppe")
        super().__init__(rule_id, labels=labels, cooldown_s=tuning.cooldown_s)
        self.polygon = polygon
        self.tuning = tuning
        self.frame_width, self.frame_height = frame_size
        self.abstained = 0
        self.compliant_seen = 0
        self._entered: Dict[int, float] = {}
        self._reported: Set[int] = set()

    def _at_frame_edge(self, box: BBox) -> bool:
        m = self.tuning.edge_margin_px
        return (
            box.x1 <= m
            or box.y1 <= m
            or box.x2 >= self.frame_width - m
            or box.y2 >= self.frame_height - m
        )

    def _worn(self, person: Track, update: TrackUpdate) -> Set[str]:
        """Which required labels overlap the top of this person's box."""
        head_bottom = person.box.y1 + person.box.height * self.tuning.head_fraction
        head = BBox(person.box.x1, person.box.y1, person.box.x2, head_bottom)
        worn: Set[str] = set()
        for track in update.confirmed:
            if track.label not in self.tuning.required:
                continue
            if track.score < self.tuning.min_confidence:
                continue
            if head.iou(track.box) > 0.0 or _contains_centre(head, track.box):
                worn.add(track.label)
        return worn

    def evaluate(
        self, camera_id: str, update: TrackUpdate, wall_ts: float
    ) -> List[Event]:
        events: List[Event] = []
        inside: Set[int] = set()
        for person in update.confirmed:
            if not self.matches(person):
                continue
            if person.score < self.tuning.min_confidence:
                continue
            if not self.polygon.contains(person.foot):
                continue
            inside.add(person.track_id)
            entered = self._entered.setdefault(person.track_id, update.ts)
            if update.ts - entered < self.tuning.grace_s:
                continue
            if self._at_frame_edge(person.box):
                self.abstained += 1
                continue
            missing = sorted(set(self.tuning.required) - self._worn(person, update))
            if not missing:
                self.compliant_seen += 1
                continue
            if person.track_id in self._reported:
                continue
            if not self._cooled(RetailEventKind.PPE_VIOLATION.value, update.ts):
                self.suppressed += 1
                continue
            self._mark(RetailEventKind.PPE_VIOLATION.value, update.ts)
            self._reported.add(person.track_id)
            events.append(
                Event(
                    kind=RetailEventKind.PPE_VIOLATION,
                    camera_id=camera_id,
                    ts=update.ts,
                    wall_ts=wall_ts,
                    rule_id=self.rule_id,
                    track_id=person.track_id,
                    label=person.label,
                    score=person.score,
                    box=person.box,
                    zone=self.polygon.name,
                    dwell_s=round(update.ts - entered, 2),
                    detail={
                        "missing": missing,
                        "required": list(self.tuning.required),
                        "record_clip": True,
                    },
                )
            )
        for track_id in list(self._entered):
            if track_id not in inside:
                del self._entered[track_id]
                self._reported.discard(track_id)
        return events

    def forget(self, track_id: int) -> None:
        self._entered.pop(track_id, None)
        self._reported.discard(track_id)


def _contains_centre(outer: BBox, inner: BBox) -> bool:
    cx, cy = inner.centre
    return outer.x1 <= cx <= outer.x2 and outer.y1 <= cy <= outer.y2


# ==========================================================================
# After hours
# ==========================================================================

_DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def local_minutes(wall_ts: float, utc_offset_minutes: int) -> Tuple[str, int, str]:
    """``(weekday, minutes past local midnight, YYYY-MM-DD)`` from unix seconds.

    Written out rather than using `datetime`, for two reasons that both matter
    on this box. `datetime.fromtimestamp` reads the host's timezone, which on a
    freshly imaged RK3588 is UTC no matter what the shop's address says; and
    `docs/architecture.md` Rule 1 bans host-clock reads in the parts of this
    tree that must be testable, so a function whose answer depends on an
    ambient setting is a function no test can pin down.
    """
    total = int(wall_ts // 60) + int(utc_offset_minutes)
    days, minutes = divmod(total, 1440)
    # 1 Jan 1970 was a Thursday.
    weekday = _DAY_NAMES[(days + 3) % 7]
    return weekday, minutes, _civil_date(days)


def _civil_date(days_since_epoch: int) -> str:
    """Days since 1970-01-01 to ``YYYY-MM-DD``, by Howard Hinnant's algorithm."""
    z = days_since_epoch + 719468
    era = (z if z >= 0 else z - 146096) // 146097
    doe = z - era * 146097
    yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
    y = yoe + era * 400
    doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
    mp = (5 * doy + 2) // 153
    d = doy - (153 * mp + 2) // 5 + 1
    m = mp + 3 if mp < 10 else mp - 9
    if m <= 2:
        y += 1
    return f"{y:04d}-{m:02d}-{d:02d}"


class AfterHoursRule(Rule):
    """Somebody is inside while the shop is shut.

    **The refusal:** the grace windows. Staff cash up after the shutters come
    down and open up before they go back, and a rule that reports both is a
    rule that reports the owner every single night. `grace_after_close_s` and
    `grace_before_open_s` are how the shop says when "closed" starts meaning
    something, and they are per site because a bakery and a phone shop do not
    agree about mornings.

    The severity decision -- siren, push, or a line in a report -- is not here.
    `docs/architecture.md` Rule 2 puts that on the hub, and this box does not
    know whether the premises are armed.
    """

    def __init__(
        self,
        rule_id: str,
        polygon: Polygon,
        tuning: AfterHoursTuning,
        *,
        labels: Sequence[str] = ("person",),
    ):
        tuning.validate(f"{rule_id}.after_hours")
        super().__init__(rule_id, labels=labels, cooldown_s=tuning.cooldown_s)
        self.polygon = polygon
        self.tuning = tuning
        self.inside_open_hours = 0

    def is_closed(self, wall_ts: float) -> bool:
        t = self.tuning
        weekday, minutes, date = local_minutes(wall_ts, t.utc_offset_minutes)
        if date in t.holidays:
            return True
        window = t.hours.get(weekday)
        if window is None:
            return True
        open_min, close_min = window
        start = open_min - t.grace_before_open_s / 60.0
        end = close_min + t.grace_after_close_s / 60.0
        return not (start <= minutes <= end)

    def evaluate(
        self, camera_id: str, update: TrackUpdate, wall_ts: float
    ) -> List[Event]:
        people = [
            t
            for t in update.confirmed
            if self.matches(t)
            and t.score >= self.tuning.min_confidence
            and self.polygon.contains(t.foot)
        ]
        if not people:
            return []
        if not self.is_closed(wall_ts):
            self.inside_open_hours += len(people)
            return []
        if not self._cooled(RetailEventKind.AFTER_HOURS_MOTION.value, update.ts):
            self.suppressed += 1
            return []
        self._mark(RetailEventKind.AFTER_HOURS_MOTION.value, update.ts)
        weekday, minutes, date = local_minutes(
            wall_ts, self.tuning.utc_offset_minutes
        )
        worst = max(people, key=lambda t: t.score)
        return [
            Event(
                kind=RetailEventKind.AFTER_HOURS_MOTION,
                camera_id=camera_id,
                ts=update.ts,
                wall_ts=wall_ts,
                rule_id=self.rule_id,
                track_id=worst.track_id,
                label=worst.label,
                score=worst.score,
                box=worst.box,
                zone=self.polygon.name,
                detail={
                    "people": len(people),
                    "local_date": date,
                    "local_weekday": weekday,
                    "local_minute": minutes,
                    "record_clip": True,
                },
            )
        ]


# ==========================================================================
# Attendance
# ==========================================================================


@dataclass(frozen=True)
class IdentityMatch:
    staff_id: str
    staff_name: str
    #: Embedding distance to the gallery entry. Smaller is closer.
    distance: float
    #: Distance to the next-nearest gallery entry, or `None` if the gallery
    #: holds one person. The margin is what stops two similar faces being
    #: resolved by a coin toss.
    runner_up_distance: Optional[float] = None


class IdentityMatcher(Protocol):
    """Whatever turns a track into a name. Not implemented in this repository.

    Threading and lifetime match `models.base.Detector`: one thread, and
    `match` must return rather than raise when it simply does not know.
    """

    def match(self, camera_id: str, track: Track) -> Optional[IdentityMatch]: ...


class NullIdentityMatcher:
    """Knows nobody, and says so. What a box with no face model actually has.

    This is not a placeholder to be replaced before shipping. It is the correct
    behaviour for every site that has not enrolled a consenting gallery, and
    with it `AttendanceRule` still does something useful: it produces timed
    in/out punches at the staff door for a human to attach names to, which is
    strictly better than the paper register it replaces and involves no
    biometric data at all.
    """

    def match(self, camera_id: str, track: Track) -> Optional[IdentityMatch]:
        return None


@dataclass(frozen=True)
class AttendancePunch:
    """Matches `AttendancePunch` in `app/src/business/types.ts`."""

    staff_id: Optional[str]
    staff_name: Optional[str]
    wall_ts: float
    ts: float
    direction: str  # "in" | "out"
    track_id: int
    #: Why this punch has no name, when it has none.
    unidentified_reason: Optional[str] = None
    distance: Optional[float] = None

    @property
    def identified(self) -> bool:
        return self.staff_id is not None

    def to_dict(self, site_id: str) -> Dict[str, object]:
        return {
            "staffId": self.staff_id,
            "staffName": self.staff_name,
            "siteId": site_id,
            "at": round(self.wall_ts * 1000.0),
            "direction": self.direction,
            "source": "vision",
            "unidentifiedReason": self.unidentified_reason,
        }


class AttendanceRule(Rule):
    """In/out punches at the staff door, named only when a name is certain.

    **The refusal, and it is the whole rule:** three separate conditions have
    to hold before a punch carries a name -- a matcher exists, its distance is
    within `max_distance`, and the runner-up is at least `min_margin` further
    away. Fail any of them and the punch is recorded as *unidentified* with the
    reason, for a human to resolve.

    Every one of those is the same failure: attendance drives pay. A punch
    assigned to the wrong person docks somebody's wages and credits somebody
    else's, it is discovered at the end of the month, and it is discovered by
    the person who was underpaid. There is no confidence level at which
    guessing is better than an empty cell somebody fills in.
    """

    def __init__(
        self,
        rule_id: str,
        line: Segment,
        tuning: AttendanceTuning,
        *,
        matcher: Optional[IdentityMatcher] = None,
        labels: Sequence[str] = ("person",),
    ):
        tuning.validate(f"{rule_id}.attendance")
        super().__init__(rule_id, labels=labels, cooldown_s=0.0)
        self.line = line
        self.tuning = tuning
        self.matcher: IdentityMatcher = matcher or NullIdentityMatcher()
        self._watch = _LineWatcher(line, lockout_s=0.0)
        self._inward = 1 if tuning.inward == "forward" else -1
        self._last_punch: Dict[str, float] = {}
        self.punches: List[AttendancePunch] = []
        self.unidentified = 0
        self.lockout_suppressed = 0

    def _identify(self, camera_id: str, track: Track) -> Tuple[
        Optional[IdentityMatch], Optional[str]
    ]:
        match = self.matcher.match(camera_id, track)
        if match is None:
            return None, (
                "no face match: this box has no enrolled gallery for this site, "
                "so the punch is timed but not named"
            )
        if match.distance > self.tuning.max_distance:
            return None, (
                f"nearest gallery entry was {match.distance:.3f} away, past the "
                f"{self.tuning.max_distance:.3f} threshold; naming the nearest "
                "face is how the wrong person's pay gets docked"
            )
        runner_up = match.runner_up_distance
        if runner_up is not None and runner_up - match.distance < self.tuning.min_margin:
            return None, (
                f"two gallery entries within {runner_up - match.distance:.3f} of "
                "each other; the margin is too small to tell them apart"
            )
        return match, None

    def evaluate(
        self, camera_id: str, update: TrackUpdate, wall_ts: float
    ) -> List[Event]:
        events: List[Event] = []
        for track in update.confirmed:
            if not self.matches(track) or track.score < self.tuning.min_confidence:
                continue
            side = self._watch.crossing(track, update.ts)
            if side is None:
                continue
            direction = "in" if side == self._inward else "out"
            match, reason = self._identify(camera_id, track)
            key = (
                f"{match.staff_id}:{direction}"
                if match is not None
                else f"track{track.track_id}:{direction}"
            )
            last = self._last_punch.get(key)
            if last is not None and update.ts - last < self.tuning.repeat_lockout_s:
                self.lockout_suppressed += 1
                continue
            self._last_punch[key] = update.ts
            punch = AttendancePunch(
                staff_id=None if match is None else match.staff_id,
                staff_name=None if match is None else match.staff_name,
                wall_ts=wall_ts,
                ts=update.ts,
                direction=direction,
                track_id=track.track_id,
                unidentified_reason=reason,
                distance=None if match is None else round(match.distance, 4),
            )
            self.punches.append(punch)
            if not punch.identified:
                self.unidentified += 1
            events.append(
                Event(
                    kind=RetailEventKind.ATTENDANCE_PUNCH,
                    camera_id=camera_id,
                    ts=update.ts,
                    wall_ts=wall_ts,
                    rule_id=self.rule_id,
                    track_id=track.track_id,
                    label=track.label,
                    score=track.score,
                    box=track.box,
                    zone=self.line.name,
                    direction=direction,
                    detail={
                        "staff_id": punch.staff_id,
                        "staff_name": punch.staff_name,
                        "identified": punch.identified,
                        "unidentified_reason": reason,
                        "record_clip": False,
                    },
                )
            )
        return events

    def forget(self, track_id: int) -> None:
        self._watch.forget(track_id)
