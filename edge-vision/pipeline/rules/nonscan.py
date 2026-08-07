"""Non-scan detection: what the camera saw against what the till rang.

This is the first retail use case and the one the product is sold on. It is
also the one whose wrong answer is not a wasted notification but an accusation
against a named person, in front of their manager, that cannot be withdrawn
once it has been made. Everything below is shaped by that asymmetry.

THE ALGORITHM, IN ONE PARAGRAPH
-------------------------------
A camera over the till emits one `ItemPass` per object crossing the scan line
in the counted direction. A till exports one `PosBasket` per customer, with one
`PosLineItem` per scan. Passes are assigned to the basket whose open/close
window they fall in, then paired to that basket's scannable lines by nearest
time within `correlation_window_s`, greedily, cheapest pair first, **each side
consumed once**. Passes with no line left to pair with are the non-scans.

The one-to-one consumption is the whole algorithm. A naive "for each pass, was
there a scan within three seconds" test lets one beep excuse three items, and a
cashier sweeping three items past the scanner while beeping one is precisely
the fraud this exists to catch.

WHAT IT REFUSES TO DO, AND WHY EACH REFUSAL IS LOAD-BEARING
-----------------------------------------------------------
Every one of these is a case where the arithmetic would happily produce a
number and the number would be a false accusation.

* **No POS export covering the window.** Reported as unjudged, with the reason.
  A till the box can only see one half of is a missing integration, not a
  dishonest cashier.
* **A stream gap inside the basket window.** A gap splits one track into two
  ids, and two ids across one line is two passes for one item -- an incident
  with a clip that shows nothing wrong. Unjudged.
* **Clocks further apart than `max_skew_s`.** Below that the offset is measured
  from baskets that came out clean and corrected for. Above it the two logs are
  not correlatable and pairing on a guess would manufacture incidents in bulk.
  Unjudged, and loudly, because it is a fixable site fault.
* **Passes below `min_confidence`.** Counted and reported as a tuning signal;
  never used as evidence.
* **Unmatched count inside `tolerance_items`.** A shopper's own phone on the
  belt, a re-presented item, a bag. One item over is noise at every real till.
* **Pricing it cannot defend.** `rupees` is `None` and the basis says
  `unpriced`, never `0`. A shop owner who catches the system reporting a zero
  rupee theft stops believing the eight-thousand rupee one on the next row, and
  they are right to.
* **Naming anybody at a site that is still being tuned.** `advisory_only` is
  the default for a new site: incidents are produced and journalled so the
  thresholds can be set against a real feed, and `attribute_to_cashier` stays
  off, so no name is attached to a number nobody trusts yet.

WHERE THIS SITS RELATIVE TO THE APP
-----------------------------------
`app/src/business/correlate.ts` does the same pairing in the phone app, over
whatever the cloud has. This does it on the box, first, so an incident exists
and has a clip even if the hub is down and the phone is in another state -- the
same argument `pipeline/events.py` makes for the local journal. The incident id
derivation is deliberately byte-identical to the app's (`fnv1a64` over the
basket id and the sorted pass ids), so the same basket judged in both places
de-duplicates instead of appearing as two accusations.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from pipeline.events import Event
from pipeline.geometry import Segment, segments_intersect
from pipeline.rules.zones import Rule
from pipeline.rules.clipping import RetroClip, RetroClipper
from pipeline.rules.kinds import RetailEventKind
from pipeline.rules.tuning import NonScanTuning
from pipeline.types import Track, TrackUpdate

__all__ = [
    "ItemPass",
    "PosLineItem",
    "PosBasket",
    "ScanLineRule",
    "SkewEstimator",
    "NonScanIncident",
    "TillOutcome",
    "NonScanCorrelator",
    "price_unscanned",
    "pair_passes",
    "parse_basket",
    "load_pos_baskets",
    "fnv1a64",
]


# ==========================================================================
# Identity
# ==========================================================================


def fnv1a64(text: str) -> str:
    """FNV-1a, 64-bit, sixteen hex characters, over the UTF-8 bytes.

    A content hash, not a security primitive, and named so nobody mistakes it
    for one. It is here rather than `hashlib` for exactly one reason: the app
    derives incident ids with the same function
    (`app/src/business/correlate.ts`), and an id that differs between the box
    and the phone would show a shop owner the same basket twice, described as
    two separate thefts.
    """
    mask = 0xFFFFFFFFFFFFFFFF
    prime = 0x100000001B3
    value = 0xCBF29CE484222325
    for byte in text.encode("utf-8"):
        value = ((value ^ byte) * prime) & mask
    return f"{value:016x}"


def incident_id(basket_id: str, pass_ids: Sequence[str]) -> str:
    """Stable across re-correlation, so a late POS export updates a row.

    Derived from the basket and the offending passes rather than a counter,
    for the same reason `Event._derive_id` is: a box that restarts mid-shift
    and re-correlates must not produce a second accusation underneath the
    first.
    """
    return "ns_" + fnv1a64(f"{basket_id}|{','.join(sorted(pass_ids))}")


def pass_id_for(camera_id: str, track_id: int, ts: float) -> str:
    return "p_" + fnv1a64(f"{camera_id}|{track_id}|{ts:.3f}")


# ==========================================================================
# The two halves being correlated
# ==========================================================================


@dataclass(frozen=True)
class ItemPass:
    """One object crossing the scan line, in the counted direction.

    Two timestamps, and the distinction is the whole reason this correlator
    works at all. ``ts`` is the pipeline's monotonic clock: it orders passes
    against each other and against the frames in the clip buffer, and it never
    jumps. ``wall_ts`` is unix seconds and is the only thing comparable with a
    till's log -- and it is exactly the number an RK3588 with no RTC gets wrong
    by seconds, which is what `SkewEstimator` exists to measure.
    """

    pass_id: str
    camera_id: str
    till_id: str
    track_id: int
    ts: float
    wall_ts: float
    confidence: float
    label: str = "item"
    direction: str = "forward"
    #: True when the frame that carried this crossing followed a stream gap.
    #: A pass in that state may be the second half of one split track.
    after_gap: bool = False

    def to_dict(self) -> Dict[str, Any]:
        """The shape `app/src/business/types.ts` calls `ItemPassEvent`."""
        return {
            "id": self.pass_id,
            "tillId": self.till_id,
            "cameraId": self.camera_id,
            "trackId": self.track_id,
            "at": round(self.wall_ts * 1000.0),
            "confidence": round(self.confidence, 4),
        }


@dataclass(frozen=True)
class PosLineItem:
    """One line as the till exported it. ``at`` is unix *seconds*."""

    sku: str
    description: str
    quantity: float
    rupees: float
    at: float
    voided: bool = False


@dataclass(frozen=True)
class PosBasket:
    """One customer. The unit an incident is decided over."""

    basket_id: str
    site_id: str
    till_id: str
    opened_at: float
    closed_at: float
    lines: Tuple[PosLineItem, ...] = ()
    cashier_id: Optional[str] = None
    cashier_name: Optional[str] = None
    total_rupees: Optional[float] = None

    def __post_init__(self) -> None:
        if self.closed_at < self.opened_at:
            raise ValueError(
                f"basket {self.basket_id!r} closed before it opened; the POS "
                "export is not in the order it claims to be"
            )

    @property
    def scannable(self) -> Tuple[PosLineItem, ...]:
        """Lines that stand as evidence an item was rung.

        A voided line is not one. The item was put through the till and then
        taken off the bill, and if it still left in the bag that is a non-scan
        with an *exact* price attached -- see `price_unscanned`.
        """
        return tuple(l for l in self.lines if not l.voided)

    @property
    def voided(self) -> Tuple[PosLineItem, ...]:
        return tuple(l for l in self.lines if l.voided)


def parse_basket(raw: Mapping[str, Any]) -> PosBasket:
    """One basket from a till's JSON export.

    Times arrive in epoch **milliseconds**, because that is what every POS
    integration and the phone app use, and are held in seconds on the box,
    because that is what `Event.wall_ts` is. Converting once here is cheaper
    than a thousand-fold factor loose in the correlator.
    """
    def _sec(value: Any, what: str) -> float:
        try:
            return float(value) / 1000.0
        except (TypeError, ValueError):
            raise ValueError(f"basket {raw.get('id')!r}: {what} is not a number")

    lines = tuple(
        PosLineItem(
            sku=str(l.get("sku", "")),
            description=str(l.get("description", "")),
            quantity=float(l.get("quantity", 1)),
            rupees=float(l.get("rupees", 0.0)),
            at=_sec(l.get("at"), "line.at"),
            voided=bool(l.get("voided", False)),
        )
        for l in raw.get("lines", ())
    )
    return PosBasket(
        basket_id=str(raw["id"]),
        site_id=str(raw.get("siteId", "")),
        till_id=str(raw["tillId"]),
        opened_at=_sec(raw["openedAt"], "openedAt"),
        closed_at=_sec(raw["closedAt"], "closedAt"),
        lines=lines,
        cashier_id=raw.get("cashierId"),
        cashier_name=raw.get("cashierName"),
        total_rupees=(
            None if raw.get("totalRupees") is None else float(raw["totalRupees"])
        ),
    )


def load_pos_baskets(path: str) -> List[PosBasket]:
    """Newline-delimited JSON, one basket per line, oldest first.

    JSONL and not a database because the POS integration on a Kerala shop
    counter is a scheduled export onto a share, and because a file the box
    reads is a file a support engineer can also read when a shop owner disputes
    an incident.
    """
    baskets: List[PosBasket] = []
    with open(path, "r", encoding="utf-8") as fh:
        for number, line in enumerate(fh, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                baskets.append(parse_basket(json.loads(line)))
            except (ValueError, KeyError, TypeError) as exc:
                raise ValueError(f"{path}:{number}: {exc}") from exc
    baskets.sort(key=lambda b: (b.opened_at, b.basket_id))
    return baskets


# ==========================================================================
# The vision half
# ==========================================================================


@dataclass
class _CrossingState:
    point: Tuple[float, float]
    side: int
    last_pass_ts: float = float("-inf")


class ScanLineRule(Rule):
    """Counts objects crossing the till's scan line, and nothing else.

    Deliberately *not* `LineRule`. Three differences, each of which would be a
    defect if this were built by widening that class:

    1. **No rule-wide cooldown.** `LineRule` suppresses repeats to stop four
       people walking up one drive producing four pushes. Here, four items in
       four seconds is four items, and a cooldown would silently under-count --
       which reads as the shop being honest. A cooldown is refused at
       construction rather than defaulted to zero, because a zero somebody can
       edit is a zero somebody will edit.
    2. **A per-track lockout instead.** One track wobbling on the line must not
       count twice; a second *item* two hundred milliseconds later must.
    3. **It produces `ItemPass` records, not just events.** The correlator needs
       both clocks and the confidence, which an `Event` does not carry.
    """

    def __init__(
        self,
        rule_id: str,
        line: Segment,
        *,
        till_id: str,
        labels: Sequence[str] = ("item",),
        direction: str = "forward",
        min_score: float = 0.0,
        lockout_s: float = 0.8,
        emit_events: bool = True,
        gap_taint_s: float = 3.0,
        cooldown_s: float = 0.0,
    ):
        if cooldown_s:
            raise ValueError(
                f"scan line {rule_id!r}: a rule-wide cooldown of {cooldown_s}s "
                "would drop real items during a busy basket and report the "
                "till as clean. Use lockout_s, which is per track."
            )
        super().__init__(rule_id, labels=labels, cooldown_s=0.0)
        if direction not in ("forward", "reverse"):
            raise ValueError(
                f"scan line {rule_id!r}: direction must be 'forward' or "
                f"'reverse', got {direction!r}. 'any' would count an item the "
                "cashier pulled back towards themselves as a second item."
            )
        self.line = line
        self.till_id = till_id
        self.direction = direction
        self.min_score = float(min_score)
        self.lockout_s = float(lockout_s)
        self.emit_events = emit_events
        #: How long after a stream gap a pass is still treated as possibly the
        #: second half of one split track. It has to outlast the time a
        #: re-acquired track needs to be confirmed and reach the line -- a
        #: taint that expires on the very next frame marks nothing at all,
        #: because nothing is confirmed one frame after a reset.
        self.gap_taint_s = float(gap_taint_s)
        self._wanted = 1 if direction == "forward" else -1
        self._state: Dict[int, _CrossingState] = {}
        #: Passes since the last drain. The correlator empties this.
        self.pending: List[ItemPass] = []
        self.passes_seen = 0
        self.reverse_crossings = 0
        self.lockout_suppressed = 0
        self.below_score = 0
        self._gap_ts: Optional[float] = None

    # -- driving -----------------------------------------------------------

    def note_gap(self, ts: Optional[float] = None) -> None:
        """Told by the pipeline that the stream jumped.

        Passes for the next `gap_taint_s` are marked, because after a gap a
        returning subject is given a new track id -- one item, two passes, one
        false accusation with a clip that shows nothing wrong. The correlator
        declines to judge a basket containing one.

        ``ts`` is the pipeline's monotonic clock. Omitting it taints every
        subsequent pass until the next gap, which is the safe direction for a
        caller that does not have the frame to hand.
        """
        self._gap_ts = float("inf") if ts is None else float(ts)
        self._state.clear()

    def _tainted(self, ts: float) -> bool:
        if self._gap_ts is None:
            return False
        if self._gap_ts == float("inf"):
            return True
        return ts - self._gap_ts <= self.gap_taint_s

    def drain(self) -> List[ItemPass]:
        out = self.pending
        self.pending = []
        return out

    def evaluate(
        self, camera_id: str, update: TrackUpdate, wall_ts: float
    ) -> List[Event]:
        events: List[Event] = []
        for track in update.confirmed:
            if not self.matches(track):
                continue
            if track.score < self.min_score:
                self.below_score += 1
                continue
            crossed = self._crossing(track, update.ts)
            if crossed is None:
                continue
            if crossed != self._wanted:
                self.reverse_crossings += 1
                continue
            item = ItemPass(
                pass_id=pass_id_for(camera_id, track.track_id, update.ts),
                camera_id=camera_id,
                till_id=self.till_id,
                track_id=track.track_id,
                ts=update.ts,
                wall_ts=wall_ts,
                confidence=round(track.score, 4),
                label=track.label,
                direction=self.direction,
                after_gap=self._tainted(update.ts),
            )
            self.pending.append(item)
            self.passes_seen += 1
            if self.emit_events:
                events.append(self._event(item))
        return events

    def _crossing(self, track: Track, ts: float) -> Optional[int]:
        foot = track.foot
        side = self.line.side(foot)
        if side == 0:
            # Exactly on the line. Wait for a frame that is unambiguous rather
            # than guessing a direction -- the same reasoning as `LineRule`.
            return None
        previous = self._state.get(track.track_id)
        last_pass = float("-inf") if previous is None else previous.last_pass_ts
        if previous is None or previous.side == side:
            self._state[track.track_id] = _CrossingState(foot, side, last_pass)
            return None
        crossed_segment = segments_intersect(
            previous.point, foot, self.line.a, self.line.b
        )
        self._state[track.track_id] = _CrossingState(foot, side, last_pass)
        if not crossed_segment:
            # The infinite line flipped but the segment did not: the object
            # went round the end of the belt.
            return None
        if ts - last_pass < self.lockout_s:
            self.lockout_suppressed += 1
            return None
        self._state[track.track_id].last_pass_ts = ts
        return side

    def _event(self, item: ItemPass) -> Event:
        return Event(
            kind=RetailEventKind.ITEM_PASS,
            camera_id=item.camera_id,
            ts=item.ts,
            wall_ts=item.wall_ts,
            rule_id=self.rule_id,
            track_id=item.track_id,
            label=item.label,
            score=item.confidence,
            zone=self.line.name,
            direction=item.direction,
            detail={
                "pass_id": item.pass_id,
                "till_id": item.till_id,
                # Deliberately not a clip trigger. One clip per item is the
                # whole shop's footage; the incident cuts what it needs out of
                # `RetroClipper` once it knows there is an incident.
                "record_clip": False,
                **({"after_gap": True} if item.after_gap else {}),
            },
        )

    def forget(self, track_id: int) -> None:
        self._state.pop(track_id, None)


# ==========================================================================
# Pairing, pricing and skew
# ==========================================================================


def pair_passes(
    passes: Sequence[ItemPass],
    lines: Sequence[PosLineItem],
    window_s: float,
    *,
    skew_s: float = 0.0,
) -> Tuple[List[Tuple[int, int, float]], List[int]]:
    """Greedy nearest-time one-to-one pairing.

    Returns ``(pairs, unmatched_pass_indexes)`` where a pair is
    ``(pass_index, line_index, delta_s)``. Cheapest pair first, ties broken by
    index so the answer never depends on dictionary order, and each side
    consumed once.

    ``skew_s`` is added to each pass's wall clock before comparing: it is the
    measured offset between the till's clock and the box's, and applying it
    here rather than mutating the passes keeps the raw observation intact for
    the journal.
    """
    candidates: List[Tuple[float, int, int]] = []
    for pi, item in enumerate(passes):
        at = item.wall_ts + skew_s
        for li, line in enumerate(lines):
            delta = abs(line.at - at)
            if delta <= window_s:
                candidates.append((delta, pi, li))
    candidates.sort()
    taken_passes: Set[int] = set()
    taken_lines: Set[int] = set()
    pairs: List[Tuple[int, int, float]] = []
    for delta, pi, li in candidates:
        if pi in taken_passes or li in taken_lines:
            continue
        taken_passes.add(pi)
        taken_lines.add(li)
        pairs.append((pi, li, delta))
    unmatched = [i for i in range(len(passes)) if i not in taken_passes]
    return pairs, unmatched


def price_unscanned(
    count: int,
    scannable: Sequence[PosLineItem],
    *,
    voided_matched: Sequence[PosLineItem] = (),
    site_median_rupees: Optional[float] = None,
) -> Tuple[Optional[float], str]:
    """Put a number on what walked out, or refuse to.

    The order is the order of defensibility, because the first question a shop
    owner asks about a figure is where it came from and "the algorithm" is the
    answer that loses the account.

    1. ``pos_exact`` -- every unmatched pass lines up with a *voided* line.
       The till knows precisely what that item cost, because it rang it and
       then took it off the bill while the item went into the bag. This is the
       best evidence the system can ever have and it is also the cleanest
       fraud pattern.
    2. ``basket_mean`` -- what this basket cost per item.
    3. ``site_median`` -- what this shop's baskets usually cost per item.
    4. ``unpriced`` -- `None`. Never zero.
    """
    if count <= 0:
        return None, "unpriced"
    if len(voided_matched) == count and count > 0:
        exact = sum(l.rupees for l in voided_matched)
        if exact > 0:
            return round(exact, 2), "pos_exact"
    units = sum(max(0.0, l.quantity) for l in scannable)
    value = sum(l.rupees for l in scannable)
    if units > 0 and value > 0:
        return round((value / units) * count, 2), "basket_mean"
    if site_median_rupees is not None and site_median_rupees > 0:
        return round(site_median_rupees * count, 2), "site_median"
    return None, "unpriced"


class SkewEstimator:
    """The offset between the till's clock and this box's, measured.

    Nobody sets this. It is measured, in two stages, and the two stages exist
    because of a failure found while building the fixtures rather than a
    failure imagined at a desk.

    **Stage one: calibration, before anything is judged.** The obvious approach
    -- learn the offset from baskets that came out clean -- is circular when
    the offset is larger than the gap between baskets, and at a busy counter
    that gap is two seconds. A four-second-fast till PC does not merely break
    the matching; it puts a pass in the *wrong basket entirely*, and the wrong
    basket then produces a clean-looking pairing that "confirms" a completely
    fictitious offset. The scene `till_lane_clock_skew` did exactly that, and
    the resulting incident named the wrong basket while looking perfectly
    self-consistent.

    So the offset is found first, from the two raw time series and nothing
    else: slide the whole pass stream against the whole line stream and take
    the alignment that lines up the most events. No basket membership is
    involved, so nothing can be corrupted by it. The peak has to be a clear
    winner -- strictly better than every alignment more than a second away --
    or the till is reported as uncalibrated and **nothing is judged at all**.

    **Stage two: tracking, once calibrated.** After that, baskets whose counts
    agree give a direct differential measurement, and the median of the recent
    ones tracks drift. The median rather than the mean, because one basket
    where a customer left an item on the belt for a minute should not move the
    estimate at all, and with a mean it moves it by a twentieth of a minute.

    A basket with a count mismatch never teaches either stage, so a genuine
    non-scan can never drag the correction towards excusing itself.
    """

    #: How close two events must be to count as aligned during the search.
    #: Tighter than the correlation window on purpose: the search wants a sharp
    #: peak, and a wide tolerance makes every offset look equally good.
    ALIGN_TOLERANCE_S = 0.4
    #: Grid step for the search. Refined afterwards by taking the median of the
    #: pairs the winning offset produced, so this is resolution, not accuracy.
    ALIGN_STEP_S = 0.05
    #: Alignments this far from the winner must all be strictly worse, or the
    #: series is periodic enough that the answer is a coin toss.
    ALIGN_UNIQUE_S = 1.0
    #: Fewest aligned events that can establish an offset at all.
    ALIGN_MIN_EVENTS = 3

    def __init__(self, *, sample_baskets: int = 20, max_skew_s: float = 5.0):
        self.sample_baskets = max(1, int(sample_baskets))
        self.max_skew_s = float(max_skew_s)
        self._samples: List[float] = []
        self._calibration: Optional[float] = None
        #: Aligned event count behind the calibration, for the health report.
        self.calibration_support = 0

    @property
    def samples(self) -> List[float]:
        return list(self._samples)

    @property
    def calibrated(self) -> bool:
        return self._calibration is not None

    def calibrate(
        self, pass_times: Sequence[float], line_times: Sequence[float]
    ) -> bool:
        """Find the offset that aligns the two streams. True if it is unambiguous.

        ``pass_times`` are on this box's clock, ``line_times`` on the till's,
        and the answer is the number of seconds to add to a pass to land on the
        till's clock.
        """
        if (
            len(pass_times) < self.ALIGN_MIN_EVENTS
            or len(line_times) < self.ALIGN_MIN_EVENTS
        ):
            return False
        passes = sorted(pass_times)
        lines = sorted(line_times)
        steps = int(round(self.max_skew_s / self.ALIGN_STEP_S))
        scored: List[Tuple[int, float]] = []
        for k in range(-steps, steps + 1):
            offset = k * self.ALIGN_STEP_S
            scored.append((self._aligned(passes, lines, offset), offset))
        # Most aligned events wins; among equals prefer the smallest shift,
        # because "the clocks agree" is the hypothesis that needs least
        # evidence.
        best_count, best_offset = max(scored, key=lambda s: (s[0], -abs(s[1])))
        if best_count < self.ALIGN_MIN_EVENTS:
            return False
        rival = max(
            (c for c, o in scored if abs(o - best_offset) > self.ALIGN_UNIQUE_S),
            default=0,
        )
        if best_count <= rival:
            # Evenly spaced items align just as well one item out. Refusing
            # here is the difference between correcting a clock and inventing
            # a correction.
            return False
        deltas = self._pair_deltas(passes, lines, best_offset)
        self._calibration = _median(deltas) if deltas else best_offset
        self.calibration_support = best_count
        return True

    def calibrate_to(self, offset_s: float) -> None:
        """Assert a known offset instead of measuring one.

        For a till whose clock has been verified at commissioning -- NTP on,
        checked against the box -- and for tests. It is deliberately explicit:
        the box will not assume two machines agree, but a person who has
        checked may say so.
        """
        self._calibration = float(offset_s)
        self.calibration_support = 0

    def _aligned(
        self, passes: Sequence[float], lines: Sequence[float], offset: float
    ) -> int:
        return len(self._pair_deltas(passes, lines, offset))

    def _pair_deltas(
        self, passes: Sequence[float], lines: Sequence[float], offset: float
    ) -> List[float]:
        """Greedy one-to-one walk over two sorted streams at a fixed offset."""
        deltas: List[float] = []
        i = j = 0
        while i < len(passes) and j < len(lines):
            delta = lines[j] - (passes[i] + offset)
            if abs(delta) <= self.ALIGN_TOLERANCE_S:
                deltas.append(lines[j] - passes[i])
                i += 1
                j += 1
            elif delta > 0:
                i += 1
            else:
                j += 1
        return deltas

    def observe(self, passes: Sequence[ItemPass], lines: Sequence[PosLineItem]) -> None:
        """Learn from one basket, if it is one that can teach anything."""
        if len(passes) != len(lines) or len(passes) < 2:
            return
        ordered_passes = sorted(passes, key=lambda p: p.wall_ts)
        ordered_lines = sorted(lines, key=lambda l: l.at)
        deltas = [
            line.at - item.wall_ts
            for item, line in zip(ordered_passes, ordered_lines)
        ]
        self._samples.append(_median(deltas))
        if len(self._samples) > self.sample_baskets:
            del self._samples[: len(self._samples) - self.sample_baskets]

    @property
    def skew_s(self) -> float:
        """Seconds to add to a pass's wall clock to land on the till's."""
        if self._samples:
            return _median(self._samples)
        if self._calibration is not None:
            return self._calibration
        return 0.0

    @property
    def reliable(self) -> bool:
        """False when the two clocks are too far apart to correlate at all.

        Not a rounding concern. Two machines five seconds apart, matched
        against a three-second window, produce a non-scan on *every* basket in
        the shop -- a hundred accusations a day, every one of them false, from
        a fault an installer fixes by turning NTP on at the till.
        """
        return abs(self.skew_s) <= self.max_skew_s


def _median(values: Sequence[float]) -> float:
    ordered = sorted(values)
    n = len(ordered)
    if n == 0:  # pragma: no cover - guarded by callers
        return 0.0
    mid = n // 2
    if n % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


# ==========================================================================
# The incident
# ==========================================================================


@dataclass(frozen=True)
class NonScanIncident:
    """A basket where more items crossed the belt than were rung.

    Every field that could be unknown is allowed to be `None` rather than
    defaulted, and `rupee_basis` travels with `rupees` always. That is Rule 3
    from `docs/architecture.md` applied to money: an unknown is not a zero, and
    a figure with no stated derivation is a figure nobody can defend.
    """

    incident_id: str
    site_id: str
    till_id: str
    camera_id: str
    basket_id: str
    #: Unix seconds of the first offending pass -- the moment the act began,
    #: which is where a manager wants the clip to start.
    at: float
    #: The same instant on the pipeline's monotonic clock, for the clip cut.
    at_ts: float
    items_seen: int
    items_scanned: int
    unscanned_count: int
    rupees: Optional[float]
    rupee_basis: str
    #: Lowest detector confidence among the offending passes.
    confidence: float
    pass_ids: Tuple[str, ...]
    cashier_id: Optional[str]
    cashier_name: Optional[str]
    #: Produced while the site is still being tuned. Real, journalled, and not
    #: to be presented to anybody as a finding.
    advisory: bool
    tuning_revision: int
    tuning_fingerprint: str
    clip: Optional[RetroClip] = None
    #: Everything the box abstained from, or corrected for, on the way here.
    notes: Tuple[str, ...] = ()
    skew_applied_s: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "id": self.incident_id,
            "kind": "non_scan",
            "siteId": self.site_id,
            "tillId": self.till_id,
            "cameraId": self.camera_id,
            "posTransactionId": self.basket_id,
            "at": round(self.at * 1000.0),
            "itemsSeen": self.items_seen,
            "itemsScanned": self.items_scanned,
            "unscannedCount": self.unscanned_count,
            "rupees": self.rupees,
            "rupeeBasis": self.rupee_basis,
            "confidence": round(self.confidence, 4),
            "cashierId": self.cashier_id,
            "cashierName": self.cashier_name,
            "advisory": self.advisory,
            "tuningRevision": self.tuning_revision,
            "tuningFingerprint": self.tuning_fingerprint,
            "passIds": list(self.pass_ids),
            "skewAppliedS": round(self.skew_applied_s, 3),
        }
        if self.notes:
            payload["notes"] = list(self.notes)
        if self.clip is not None:
            payload["clipId"] = self.clip.clip_id
            payload["clipSeconds"] = round(self.clip.duration, 2)
            payload["clipTruncated"] = self.clip.truncated
        else:
            payload["clipId"] = None
        return payload

    def to_event(self) -> Event:
        detail: Dict[str, Any] = {
            "till_id": self.till_id,
            "basket_id": self.basket_id,
            "items_seen": self.items_seen,
            "items_scanned": self.items_scanned,
            "unscanned_count": self.unscanned_count,
            "rupees": self.rupees,
            "rupee_basis": self.rupee_basis,
            "advisory": self.advisory,
            "tuning_revision": self.tuning_revision,
            "tuning_fingerprint": self.tuning_fingerprint,
            "pass_ids": list(self.pass_ids),
            "incident_id": self.incident_id,
            "skew_applied_s": round(self.skew_applied_s, 3),
        }
        if self.cashier_id is not None:
            detail["cashier_id"] = self.cashier_id
        if self.cashier_name is not None:
            detail["cashier_name"] = self.cashier_name
        if self.notes:
            detail["notes"] = list(self.notes)
        if self.clip is not None:
            detail.update(self.clip.to_detail())
        return Event(
            kind=RetailEventKind.NON_SCAN,
            camera_id=self.camera_id,
            ts=self.at_ts,
            wall_ts=self.at,
            rule_id=f"nonscan.{self.till_id}",
            zone=self.till_id,
            score=round(self.confidence, 4),
            clip_id=None if self.clip is None else self.clip.clip_id,
            clip_path=None if self.clip is None else self.clip.path,
            detail=detail,
        )


@dataclass(frozen=True)
class TillOutcome:
    """What one basket produced. Exactly one of `incident` / `unjudged` is set.

    A basket that produced neither -- the ordinary case, a till doing its job
    -- has both `None`, and that is the answer the shop wants most days.
    """

    basket_id: str
    till_id: str
    incident: Optional[NonScanIncident] = None
    unjudged: Optional[str] = None
    unjudged_reason: Optional[str] = None
    passes_considered: int = 0
    passes_dropped_low_confidence: int = 0
    matched_pairs: int = 0
    skew_applied_s: float = 0.0

    @property
    def clean(self) -> bool:
        return self.incident is None and self.unjudged is None

    def to_event(self) -> Optional[Event]:
        """The unjudged case as an event. Incidents make their own."""
        if self.unjudged is None:
            return None
        return Event(
            kind=RetailEventKind.NON_SCAN_UNJUDGED,
            camera_id="",
            ts=0.0,
            wall_ts=0.0,
            rule_id=f"nonscan.{self.till_id}",
            zone=self.till_id,
            detail={
                "basket_id": self.basket_id,
                "code": self.unjudged,
                "reason": self.unjudged_reason,
                "passes": self.passes_considered,
            },
        )


# ==========================================================================
# The correlator
# ==========================================================================

_UNJUDGED_REASONS = {
    "stream_gap": (
        "the camera stream had a gap inside this basket's window, so the belt "
        "count is unreliable in both directions. Items can cross unseen, which "
        "under-counts and is harmless; and a track re-acquired on the near side "
        "of the line after the gap can cross a second time, which over-counts "
        "and is an accusation. Nothing in the footage says which happened, so "
        "nothing is judged from it."
    ),
    "skew_unreliable": (
        "the till's clock and this box's clock are further apart than the "
        "correlation can survive. Every basket would come out as a non-scan "
        "and every one of them would be false. Fix the clocks (NTP on the till "
        "PC) rather than widening the window."
    ),
    "skew_unmeasured": (
        "this till's clock could not be pinned against this box's. Sliding the "
        "camera's pass times against the till's scan times produced no clear "
        "winner, so a mismatch cannot be told apart from drift and nothing is "
        "judged. Usual causes: too little traffic to align yet, a POS export "
        "with missing rows, or a camera that is not looking at this till. At a "
        "till whose PC is a few seconds out, judging before measuring accuses "
        "every basket in the shop."
    ),
    "no_pos_lines": (
        "items crossed the belt and the till reported this basket with no "
        "scannable lines at all. That is a till that was not logged in, a "
        "voided-off basket, or a broken export -- not a basket to accuse "
        "anybody over."
    ),
    "orphan_passes": (
        "items crossed the belt outside any basket the till reported. Either "
        "the till was not logged in, or the POS export is missing rows. "
        "Nothing can be judged from one half."
    ),
}


class NonScanCorrelator:
    """One till: passes in, baskets in, incidents out.

    One instance per till rather than per camera. A till is what a basket
    belongs to and what a cashier signs into; a camera may cover two lanes, and
    correlating a lane's passes against the neighbour's baskets is the one
    arithmetic error in this whole feature that produces confident, plausible,
    entirely fictitious incidents.
    """

    def __init__(
        self,
        *,
        site_id: str,
        till_id: str,
        camera_id: str,
        tuning: NonScanTuning,
        tuning_revision: int = 1,
        tuning_fingerprint: str = "",
        clipper: Optional[RetroClipper] = None,
    ):
        tuning.validate(f"{site_id}.{till_id}.non_scan")
        self.site_id = site_id
        self.till_id = till_id
        self.camera_id = camera_id
        self.tuning = tuning
        self.tuning_revision = tuning_revision
        self.tuning_fingerprint = tuning_fingerprint
        self.clipper = clipper
        self.skew = SkewEstimator(
            sample_baskets=tuning.skew_sample_baskets, max_skew_s=tuning.max_skew_s
        )
        self._passes: List[ItemPass] = []
        self._claimed: Set[str] = set()
        self._gaps: List[float] = []
        self.dropped_low_confidence = 0
        self.baskets_seen = 0
        #: Baskets waiting on calibration and on one basket of lookahead.
        #: See `ingest_basket`.
        self._queue: List[PosBasket] = []
        self._prev_end: float = float("-inf")
        #: Baskets to wait for before giving up on calibrating this till. A
        #: till whose clock cannot be pinned down produces loud unjudged
        #: reports rather than silence, because silence looks like a shop with
        #: nothing wrong in it.
        self._calibration_patience = max(4, 2 * tuning.skew_warmup_baskets)
        self.calibration_failures = 0

    # -- ingest ------------------------------------------------------------

    def observe_pass(self, item: ItemPass) -> None:
        if item.till_id != self.till_id:
            raise ValueError(
                f"correlator for till {self.till_id!r} was handed a pass from "
                f"{item.till_id!r}. Crossing tills is how this feature "
                "produces confident fiction."
            )
        self._passes.append(item)

    def observe_passes(self, items: Iterable[ItemPass]) -> None:
        for item in items:
            self.observe_pass(item)

    def note_stream_gap(self, wall_ts: float) -> None:
        """Told by the pipeline that this camera's stream jumped."""
        self._gaps.append(wall_ts)

    # -- the decision ------------------------------------------------------

    def ingest_basket(self, basket: PosBasket) -> List[TillOutcome]:
        """Queue a basket. Return whatever that made decidable.

        Two things delay a decision, and both are there because of a specific
        way this feature produces confident fiction.

        **One basket of lookahead.** `basket_tail_s` exists because bagging
        continues after the last beep, and at fifteen seconds it reaches
        straight into the next customer's basket -- at a busy counter the gap
        between baskets is two seconds. Without lookahead the first basket is
        given the next three customers' items and reported as a shoplifting,
        and the arithmetic behind that number is entirely self-consistent. So
        the tail is clipped at the next basket's opening, which means a basket
        is decided one basket late.

        **Calibration.** Until the till's clock has been pinned against this
        box's, membership itself is unreliable -- see `SkewEstimator`. Baskets
        queue until the offset is known. If it never becomes known they are all
        reported unjudged, loudly, with the site fault named.

        `flush()` settles whatever is still held at the end of a shift.
        """
        if basket.till_id != self.till_id:
            raise ValueError(
                f"correlator for till {self.till_id!r} was handed basket "
                f"{basket.basket_id!r} from till {basket.till_id!r}"
            )
        self._queue.append(basket)
        return self._settle(final=False)

    def flush(self) -> List[TillOutcome]:
        """Settle every held basket. Called at end of shift, or on shutdown."""
        return self._settle(final=True)

    def _settle(self, *, final: bool) -> List[TillOutcome]:
        t = self.tuning
        if t.skew_correction and not self.skew.calibrated:
            if len(self._queue) >= t.skew_warmup_baskets:
                self._try_calibrate()
            if not self.skew.calibrated:
                out_of_patience = len(self._queue) >= self._calibration_patience
                if not (final or out_of_patience):
                    return []
                if out_of_patience:
                    self.calibration_failures += 1

        settled: List[TillOutcome] = []
        while self._queue:
            if len(self._queue) == 1 and not final:
                break  # held for lookahead
            basket = self._queue.pop(0)
            next_opened = self._queue[0].opened_at if self._queue else None
            settled.append(self._decide(basket, next_opened))
        return settled

    def _try_calibrate(self) -> bool:
        """Align the whole pass stream against the whole line stream.

        Deliberately uses no basket membership: membership is the thing the
        offset is needed to compute, and estimating it from membership is the
        circularity that produced a confident, wrong answer in
        `till_lane_clock_skew`.
        """
        lines: List[float] = []
        for basket in self._queue:
            lines.extend(line.at for line in basket.scannable)
        if not lines:
            return False
        span_lo = min(lines) - self.tuning.max_skew_s - self.tuning.basket_lead_s
        span_hi = max(lines) + self.tuning.max_skew_s + self.tuning.basket_tail_s
        passes = [
            p.wall_ts
            for p in self._passes
            if p.pass_id not in self._claimed
            and p.confidence >= self.tuning.min_confidence
            and span_lo <= p.wall_ts <= span_hi
        ]
        return self.skew.calibrate(passes, lines)

    def _decide(
        self, basket: PosBasket, next_opened_at: Optional[float]
    ) -> TillOutcome:
        self.baskets_seen += 1
        t = self.tuning
        start = basket.opened_at - t.basket_lead_s
        if self._prev_end > start:
            # Never reach back past the previous basket's boundary: the lead
            # is for a first item already on the belt, not for the last
            # customer's shopping.
            start = self._prev_end
        end = basket.closed_at + t.basket_tail_s
        if next_opened_at is not None:
            end = min(end, max(basket.closed_at, next_opened_at))
        self._prev_end = end
        skew = self.skew.skew_s if t.skew_correction else 0.0

        members = [
            p
            for p in self._passes
            if p.pass_id not in self._claimed and start <= p.wall_ts + skew <= end
        ]
        members.sort(key=lambda p: (p.wall_ts, p.pass_id))
        for item in members:
            self._claimed.add(item.pass_id)

        usable: List[ItemPass] = []
        dropped = 0
        for item in members:
            if item.confidence < t.min_confidence:
                dropped += 1
            else:
                usable.append(item)
        self.dropped_low_confidence += dropped

        scannable = basket.scannable
        # Learn the clock offset from this basket *before* deciding anything
        # about it, then re-read it. A basket where the counts agree teaches a
        # measurement whatever the offset is, and it teaches it in time to
        # judge itself -- which is what lets the very first basket at a till
        # with a four-second-fast PC come out clean instead of accusing
        # somebody. A basket where the counts disagree teaches nothing, so a
        # genuine non-scan can never drag the correction towards excusing
        # itself.
        self.skew.observe(usable, scannable)
        if t.skew_correction:
            skew = self.skew.skew_s

        def outcome(**kwargs: Any) -> TillOutcome:
            return TillOutcome(
                basket_id=basket.basket_id,
                till_id=self.till_id,
                passes_considered=len(members),
                passes_dropped_low_confidence=dropped,
                skew_applied_s=skew,
                **kwargs,
            )

        if not usable:
            # Nothing crossed the belt for this basket. Either a genuinely
            # empty lane or a camera seeing nothing -- neither is an incident.
            return outcome()

        if t.suppress_on_stream_gap and self._gap_in(start, end):
            return self._unjudged(outcome, "stream_gap")
        if t.suppress_on_stream_gap and any(p.after_gap for p in usable):
            return self._unjudged(outcome, "stream_gap")
        if t.skew_correction and not self.skew.calibrated:
            return self._unjudged(outcome, "skew_unmeasured")
        if t.skew_correction and not self.skew.reliable:
            return self._unjudged(outcome, "skew_unreliable")
        if not scannable:
            return self._unjudged(outcome, "no_pos_lines")

        pairs, unmatched = pair_passes(
            usable, scannable, t.correlation_window_s, skew_s=skew
        )
        if len(unmatched) <= t.tolerance_items:
            return outcome(matched_pairs=len(pairs))

        offending = [usable[i] for i in unmatched]
        incident = self._incident(basket, usable, offending, skew)
        return outcome(incident=incident, matched_pairs=len(pairs))

    def _unjudged(self, outcome: Any, code: str) -> TillOutcome:
        return outcome(unjudged=code, unjudged_reason=_UNJUDGED_REASONS[code])

    def _gap_in(self, start: float, end: float) -> bool:
        return any(start <= g <= end for g in self._gaps)

    def _incident(
        self,
        basket: PosBasket,
        considered: Sequence[ItemPass],
        offending: Sequence[ItemPass],
        skew: float,
    ) -> NonScanIncident:
        t = self.tuning
        # A voided line that lines up with an unmatched pass prices it exactly:
        # the till rang the item, the item went in the bag, and the line came
        # off the bill.
        voided_pairs, _ = pair_passes(
            offending, basket.voided, t.correlation_window_s, skew_s=skew
        )
        voided_matched = [basket.voided[li] for _, li, _ in voided_pairs]
        rupees, basis = price_unscanned(
            len(offending),
            basket.scannable,
            voided_matched=voided_matched,
            site_median_rupees=t.site_median_rupees,
        )

        first = min(offending, key=lambda p: p.ts)
        notes: List[str] = []
        clip = self._cut_clip(basket, first, offending, notes)

        if t.advisory_only:
            notes.append(
                "advisory: this site is still being tuned, so this incident is "
                "recorded for threshold-setting and is not a finding about any "
                "person"
            )
        if skew:
            notes.append(
                f"the till's clock was measured {skew:+.2f}s from this box's "
                "and the pass times were corrected before matching"
            )

        attribute = t.attribute_to_cashier and not t.advisory_only
        return NonScanIncident(
            incident_id=incident_id(
                basket.basket_id, [p.pass_id for p in offending]
            ),
            site_id=self.site_id,
            till_id=self.till_id,
            camera_id=self.camera_id,
            basket_id=basket.basket_id,
            at=first.wall_ts,
            at_ts=first.ts,
            items_seen=len(considered),
            items_scanned=len(basket.scannable),
            unscanned_count=len(offending),
            rupees=rupees,
            rupee_basis=basis,
            confidence=min(p.confidence for p in offending),
            pass_ids=tuple(p.pass_id for p in offending),
            cashier_id=basket.cashier_id if attribute else None,
            cashier_name=basket.cashier_name if attribute else None,
            advisory=t.advisory_only,
            tuning_revision=self.tuning_revision,
            tuning_fingerprint=self.tuning_fingerprint,
            clip=clip,
            notes=tuple(notes),
            skew_applied_s=skew,
        )

    def _cut_clip(
        self,
        basket: PosBasket,
        first: ItemPass,
        offending: Sequence[ItemPass],
        notes: List[str],
    ) -> Optional[RetroClip]:
        if self.clipper is None:
            notes.append(
                "no clip: this camera has no retrospective buffer configured, "
                "so the incident is a number without footage"
            )
            return None
        t = self.tuning
        clip = self.clipper.cut(
            f"ns{fnv1a64(basket.basket_id)[:10]}",
            self.camera_id,
            first.ts - t.clip_pre_s,
            first.ts + t.clip_post_s,
        )
        if clip is None:
            notes.append(
                "no clip: the frames covering this pass had already been "
                "evicted from the retrospective buffer by the time the basket "
                "closed. Raise clip_buffer_s for this site."
            )
            return None
        covered = sum(
            1
            for p in offending
            if clip.start_ts <= p.ts <= clip.end_ts
        )
        if covered < len(offending):
            notes.append(
                f"the clip covers {covered} of {len(offending)} unscanned "
                "items; the rest happened outside its window"
            )
        return clip

    # -- housekeeping ------------------------------------------------------

    def sweep(self, now_wall: float) -> List[TillOutcome]:
        """Retire passes no basket ever claimed, and say so.

        Called on a timer. An orphan pass is the loudest possible signal that
        the POS integration is broken at this till, and the shape of the bug it
        prevents is the ugly one: a till whose export stopped at lunchtime
        would otherwise look, from the vision side alone, like an afternoon of
        solid theft.
        """
        t = self.tuning
        horizon = now_wall - (t.basket_lead_s + t.basket_tail_s + 60.0)
        if self._queue:
            # Never retire a pass a queued basket may still claim. A basket
            # held for calibration can be minutes old, and sweeping its
            # evidence away would turn a clock fault into an "items outside
            # any basket" report -- true, useless, and pointing at the wrong
            # thing.
            oldest = min(b.opened_at for b in self._queue) - t.basket_lead_s
            horizon = min(horizon, oldest - 1.0)
        orphans = [
            p
            for p in self._passes
            if p.pass_id not in self._claimed and p.wall_ts < horizon
        ]
        keep = [p for p in self._passes if p.wall_ts >= horizon]
        self._passes = keep
        self._claimed = {p.pass_id for p in keep if p.pass_id in self._claimed}
        self._gaps = [g for g in self._gaps if g >= horizon]
        if not orphans:
            return []
        return [
            TillOutcome(
                basket_id="",
                till_id=self.till_id,
                unjudged="orphan_passes",
                unjudged_reason=_UNJUDGED_REASONS["orphan_passes"],
                passes_considered=len(orphans),
            )
        ]

    @property
    def buffered_passes(self) -> int:
        return len(self._passes)
