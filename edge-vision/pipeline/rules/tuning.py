"""Per-site tuning, versioned, with the dangerous knob guarded.

WHY THIS FILE EXISTS SEPARATELY FROM `pipeline/config.py`
--------------------------------------------------------
`config.py` describes an *install*: which camera, which URL, where the zones
are. This file describes a *judgement*: how sure the box has to be before it
tells a shop owner that a named person let ten rupees walk out of the door.
Those two change on completely different schedules. An install is surveyed once
and edited when somebody moves a camera. A judgement threshold is edited in the
first fortnight of every site going live, by someone who is watching a feed and
deciding it is too noisy -- and every one of those edits has to be attributable
afterwards, because the incidents it produced are about people.

THE ONE PARAMETER THAT MATTERS
------------------------------
``NonScanTuning.correlation_window_s``. It is how far apart a camera pass and
its till scan may be and still be believed to be the same item, and it sets the
false-positive rate more or less on its own.

* **Too tight** and ordinary clock drift between the till PC and an RK3588 with
  no RTC becomes a "non-scan": the item *was* rung, half a second outside the
  window, and the report names a cashier who did nothing. This is the failure
  mode that loses the account and it is the one that cannot be walked back --
  the accusation has already been made in front of that person's manager.
* **Too wide** and one scan excuses several passes that happened around it, so
  the sweethearting the product is sold to catch is quietly absorbed. Nobody
  complains; the product just does not work, and the shop cancels at renewal
  because "it never found anything".

There is no setting that is safe in both directions, so this file makes the
trade-off explicit rather than picking a number and hiding it:

* the default is 3.0 s, deliberately on the *generous* (fewer accusations,
  fewer catches) side of the range;
* below `MIN_SAFE_WINDOW_S` and above `MAX_USEFUL_WINDOW_S` the config is
  refused, with the reason;
* a new site starts ``advisory_only`` with ``attribute_to_cashier`` off, so the
  first fortnight produces a feed to tune against and no accusations;
* every incident carries the ``revision`` and ``fingerprint`` of the tuning that
  produced it, so a disputed report can be replayed against exactly the
  settings in force at the time rather than the ones in force today.

VERSIONING THAT BITES
---------------------
Two different things are versioned and it is worth keeping them apart.

``schema_version`` is the *shape* of the file. It is migrated forward by
`migrate_raw()`, which is code with tests, not a note in a changelog.

``revision`` + ``fingerprint`` are the *content*. ``fingerprint`` is a SHA-256
over the behavioural fields only -- not the note, not the author, not the
timestamp -- and it is stored in the file. `TuningStore.load()` recomputes it
and **refuses a file whose behaviour changed without the fingerprint being
re-stamped**. That turns "please bump the revision when you change a threshold"
from a request into a load error, which is the only version of that request
anybody follows at 9 p.m. before a demo.

**The invariant that keeps those two apart:** adding, removing or renaming a
behavioural field changes every fingerprint, so it is a `schema_version` bump
and `migrate_raw` must drop the recorded fingerprint on the way through. Skip
that and a software update refuses to load every deployed site's file, on
hardware in another district, for a reason that is nobody's fault. There is a
test for the v1 path; the next version needs one too.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "SCHEMA_VERSION",
    "MIN_SAFE_WINDOW_S",
    "MAX_USEFUL_WINDOW_S",
    "TuningError",
    "NonScanTuning",
    "FootfallTuning",
    "QueueTuning",
    "ShelfTuning",
    "PpeTuning",
    "AfterHoursTuning",
    "AttendanceTuning",
    "SiteTuning",
    "TuningStore",
    "migrate_raw",
]

#: Bumped when the *shape* of a tuning file changes. `migrate_raw` must gain a
#: step for every bump, and `test_nonscan.py` asserts that every version from 1
#: to this one loads.
SCHEMA_VERSION = 2

#: Below this, ordinary machine clock drift manufactures accusations. Measured
#: intent, not a guess: the app's correlator documents the same 3 s default and
#: the same reasoning in `app/src/business/correlate.ts`.
MIN_SAFE_WINDOW_S = 1.0
#: Above this a single beep can excuse an armful of items and the feature stops
#: doing the job it is sold for.
MAX_USEFUL_WINDOW_S = 15.0


class TuningError(ValueError):
    """A tuning file that cannot be run, with the reason and the site."""


def _reject_unknown(raw: Mapping[str, Any], known: Sequence[str], where: str) -> None:
    unknown = sorted(set(raw) - set(known))
    if unknown:
        raise TuningError(
            f"{where}: unknown key(s) {unknown}; known keys are {sorted(known)}. "
            "A knob nobody reads is a knob somebody thinks they turned."
        )


def _fields(cls: Any) -> List[str]:
    return [f.name for f in cls.__dataclass_fields__.values()]


def _from_dict(cls: Any, raw: Mapping[str, Any], where: str) -> Any:
    _reject_unknown(raw, _fields(cls), where)
    obj = cls(**dict(raw))
    obj.validate(where)
    return obj


# ==========================================================================
# Non-scan
# ==========================================================================


@dataclass(frozen=True)
class NonScanTuning:
    """Everything that decides whether a basket becomes an accusation."""

    #: The parameter. See the module docstring; this is the one that decides
    #: the false-positive rate.
    correlation_window_s: float = 3.0
    #: A pass may precede the basket opening (the first item is on the belt
    #: before the cashier touches the till) and may follow it closing (bagging
    #: continues after the last beep). Both are basket membership, not matching.
    basket_lead_s: float = 5.0
    basket_tail_s: float = 15.0
    #: Detector confidence below which a pass is not evidence of anything.
    #: Dropped passes are counted and reported, never silently discarded.
    min_confidence: float = 0.55
    #: Unmatched passes tolerated before a basket is reported at all.
    #:
    #: Zero by default, and that is deliberate. A tolerance of one means a
    #: cashier passing exactly one item per basket is invisible, which is the
    #: commonest shape sweethearting actually takes -- so the setting that
    #: looks like caution is the setting that turns the feature off. The
    #: protection against a shopper's own phone on the belt is the scan zone's
    #: geometry and `advisory_only`, not a blanket amnesty on the first item.
    #: Raise it only for a site whose reviewed feed says to, and say so in the
    #: revision note.
    tolerance_items: int = 0
    #: A single track wobbling across the line must not count twice.
    repeat_pass_lockout_s: float = 0.8
    #: The clip. Five seconds total by default -- long enough to see the hand
    #: and the item, short enough that a manager watches it.
    clip_pre_s: float = 2.0
    clip_post_s: float = 3.0
    #: The retrospective buffer the clip is cut out of. An incident is decided
    #: when the *basket* closes, which is up to `basket_tail_s` after the pass,
    #: so the footage has to still be in memory then. Validated below.
    clip_buffer_s: float = 90.0
    #: Advisory: incidents are produced and journalled, and marked so that no
    #: screen presents them as findings. The default for a new site.
    advisory_only: bool = True
    #: Put the cashier's name on the incident. Off while advisory.
    attribute_to_cashier: bool = False
    #: A stream gap can split one track in two and count one item twice, which
    #: is a false accusation with a perfectly good-looking clip attached. A
    #: basket whose window contains a gap is reported as unjudged instead.
    suppress_on_stream_gap: bool = True
    #: Estimate the till-vs-box clock offset from baskets that came out clean,
    #: and correct for it before matching.
    skew_correction: bool = True
    #: Beyond this the two clocks are not correlatable at all and the box says
    #: so rather than pairing on a guess.
    max_skew_s: float = 5.0
    skew_sample_baskets: int = 20
    #: Clean baskets that must have been measured before this till is judged
    #: at all. Correlating against a clock nobody has measured is guessing, and
    #: at a till whose PC is four seconds out the guess accuses every basket in
    #: the shop. One is enough to establish the offset; a site with a jittery
    #: till PC should raise it.
    skew_warmup_baskets: int = 1
    #: Last-resort pricing basis, from the POS feed. `None` means the site has
    #: not seen enough baskets, and then an unpriceable incident says
    #: "not priced" instead of "0".
    site_median_rupees: Optional[float] = None

    def validate(self, where: str = "non_scan") -> None:
        w = self.correlation_window_s
        if w < MIN_SAFE_WINDOW_S:
            raise TuningError(
                f"{where}: correlation_window_s={w:g} is below the "
                f"{MIN_SAFE_WINDOW_S:g} s floor. The till PC's clock and the "
                "vision box's clock are two unsynchronised machines and an "
                "RK3588 has no RTC; a window this tight turns ordinary drift "
                "into a non-scan against a cashier who scanned the item. If "
                "the site genuinely needs it this tight, fix the clocks first "
                "(NTP on the till) and record that in the note."
            )
        if w > MAX_USEFUL_WINDOW_S:
            raise TuningError(
                f"{where}: correlation_window_s={w:g} is above the "
                f"{MAX_USEFUL_WINDOW_S:g} s ceiling. At this width one beep "
                "absorbs several items passing around it, which is exactly the "
                "sweethearting this rule exists to catch. Widening the window "
                "does not make the product quieter, it makes it useless."
            )
        if self.basket_lead_s < 0 or self.basket_tail_s < 0:
            raise TuningError(f"{where}: basket lead/tail cannot be negative")
        if not 0.0 <= self.min_confidence <= 1.0:
            raise TuningError(f"{where}: min_confidence must be in [0, 1]")
        if self.tolerance_items < 0:
            raise TuningError(f"{where}: tolerance_items cannot be negative")
        if self.repeat_pass_lockout_s < 0:
            raise TuningError(f"{where}: repeat_pass_lockout_s cannot be negative")
        if self.clip_pre_s < 0 or self.clip_post_s < 0:
            raise TuningError(f"{where}: clip roll durations cannot be negative")
        if self.clip_seconds <= 0:
            raise TuningError(
                f"{where}: clip_pre_s + clip_post_s is zero. An incident with no "
                "footage is an assertion, and nobody acts on an assertion about "
                "a member of their staff."
            )
        needed = self.basket_tail_s + self.clip_post_s + 5.0
        if self.clip_buffer_s < needed:
            raise TuningError(
                f"{where}: clip_buffer_s={self.clip_buffer_s:g} is shorter than "
                f"the {needed:g} s this configuration needs. An incident is "
                "decided when the basket closes, up to basket_tail_s after the "
                "item crossed; a shorter buffer means the frames have already "
                "been evicted and every incident arrives without its clip."
            )
        if self.attribute_to_cashier and self.advisory_only:
            raise TuningError(
                f"{where}: attribute_to_cashier is on while advisory_only is "
                "also on. Advisory mode exists so a site can be tuned without "
                "anybody being named; naming them anyway defeats it. Turn "
                "advisory_only off in the same edit, and say why in the note."
            )
        if self.max_skew_s < 0:
            raise TuningError(f"{where}: max_skew_s cannot be negative")
        if self.skew_sample_baskets < 1:
            raise TuningError(f"{where}: skew_sample_baskets must be at least 1")
        if self.skew_warmup_baskets < 1 and self.skew_correction:
            raise TuningError(
                f"{where}: skew_warmup_baskets must be at least 1 while skew "
                "correction is on. Judging a till before its clock has been "
                "measured once against this box is guessing, and the guess is "
                "wrong in the direction of accusing somebody."
            )
        if self.site_median_rupees is not None and self.site_median_rupees <= 0:
            raise TuningError(
                f"{where}: site_median_rupees must be positive or absent. Zero "
                "is not 'unknown'; it is a claim that items here are free."
            )

    @property
    def clip_seconds(self) -> float:
        return self.clip_pre_s + self.clip_post_s

    @staticmethod
    def from_dict(raw: Mapping[str, Any], where: str = "non_scan") -> "NonScanTuning":
        return _from_dict(NonScanTuning, raw, where)


# ==========================================================================
# The rest of the rule set
# ==========================================================================


@dataclass(frozen=True)
class FootfallTuning:
    min_confidence: float = 0.4
    #: One person crossing back and forth in a doorway is one visit, not six.
    repeat_lockout_s: float = 2.0
    bucket_s: float = 900.0
    #: Which crossing direction of the configured line counts as "in".
    inward: str = "forward"

    def validate(self, where: str = "footfall") -> None:
        if self.inward not in ("forward", "reverse"):
            raise TuningError(f"{where}: inward must be 'forward' or 'reverse'")
        if self.bucket_s <= 0:
            raise TuningError(f"{where}: bucket_s must be positive")
        if self.repeat_lockout_s < 0:
            raise TuningError(f"{where}: repeat_lockout_s cannot be negative")
        if not 0.0 <= self.min_confidence <= 1.0:
            raise TuningError(f"{where}: min_confidence must be in [0, 1]")

    @staticmethod
    def from_dict(raw: Mapping[str, Any], where: str = "footfall") -> "FootfallTuning":
        return _from_dict(FootfallTuning, raw, where)


@dataclass(frozen=True)
class QueueTuning:
    #: People in the queue zone before anyone wants to know.
    threshold: int = 4
    #: ...for this long. A momentary clump at a till is not a queue.
    sustain_s: float = 20.0
    #: Hysteresis. Clearing at the same number as alerting gives one message
    #: per person per second while the queue hovers on the threshold.
    release_below: int = 3
    release_s: float = 20.0
    min_confidence: float = 0.4
    cooldown_s: float = 300.0
    #: Seconds per customer at the till, measured on site. `None` means the
    #: box reports the queue length and *no* wait estimate, rather than an
    #: invented one.
    service_s: Optional[float] = None

    def validate(self, where: str = "queue") -> None:
        if self.threshold < 1:
            raise TuningError(f"{where}: threshold must be at least 1")
        if self.release_below >= self.threshold:
            raise TuningError(
                f"{where}: release_below={self.release_below} is not below "
                f"threshold={self.threshold}; without hysteresis the rule "
                "alerts and clears on alternate frames."
            )
        if self.sustain_s < 0 or self.release_s < 0 or self.cooldown_s < 0:
            raise TuningError(f"{where}: durations cannot be negative")
        if self.service_s is not None and self.service_s <= 0:
            raise TuningError(f"{where}: service_s must be positive or absent")
        if not 0.0 <= self.min_confidence <= 1.0:
            raise TuningError(f"{where}: min_confidence must be in [0, 1]")

    @staticmethod
    def from_dict(raw: Mapping[str, Any], where: str = "queue") -> "QueueTuning":
        return _from_dict(QueueTuning, raw, where)


@dataclass(frozen=True)
class ShelfTuning:
    #: A gap has to survive this long. A customer taking the last packet and
    #: an assistant restocking thirty seconds later is not an alert.
    persist_s: float = 120.0
    min_confidence: float = 0.5
    cooldown_s: float = 1800.0
    #: How long the gap has to be *absent* before the persist timer resets.
    #:
    #: Without it the timer is reset by the fraction of a second between a
    #: shopper stepping in front of the shelf and their track being confirmed
    #: -- during which the gap is already hidden and the occlusion check has
    #: not yet started. The measured effect on the `shelf_aisle` fixture was a
    #: gap reported three seconds late; on a busy aisle it is a gap never
    #: reported at all, which looks exactly like a shelf that is always full.
    vanish_grace_s: float = 2.0
    #: A shopper standing at the shelf hides it. The rule abstains rather than
    #: reporting the gap it cannot currently see, and abstention pauses the
    #: persist timer instead of resetting it.
    ignore_while_occluded: bool = True

    def validate(self, where: str = "shelf") -> None:
        if self.persist_s < 0 or self.cooldown_s < 0 or self.vanish_grace_s < 0:
            raise TuningError(f"{where}: durations cannot be negative")
        if not 0.0 <= self.min_confidence <= 1.0:
            raise TuningError(f"{where}: min_confidence must be in [0, 1]")

    @staticmethod
    def from_dict(raw: Mapping[str, Any], where: str = "shelf") -> "ShelfTuning":
        return _from_dict(ShelfTuning, raw, where)


@dataclass(frozen=True)
class PpeTuning:
    #: Labels a person in the zone must be wearing. All of them, not any.
    required: Tuple[str, ...] = ("helmet",)
    #: Time to put it on after entering. Reporting somebody at the doorway
    #: still fastening their strap is how a site turns the rule off.
    grace_s: float = 10.0
    min_confidence: float = 0.5
    cooldown_s: float = 120.0
    #: A PPE box counts as worn if it overlaps the top of the person's box.
    head_fraction: float = 0.45
    #: A person whose box touches the frame edge may be wearing a vest the
    #: camera cannot see. The rule abstains, and counts the abstention.
    edge_margin_px: float = 6.0

    def validate(self, where: str = "ppe") -> None:
        if not self.required:
            raise TuningError(
                f"{where}: no required PPE labels. A PPE rule that requires "
                "nothing is a rule that never fires and always looks healthy."
            )
        if self.grace_s < 0 or self.cooldown_s < 0:
            raise TuningError(f"{where}: durations cannot be negative")
        if not 0.0 < self.head_fraction <= 1.0:
            raise TuningError(f"{where}: head_fraction must be in (0, 1]")
        if self.edge_margin_px < 0:
            raise TuningError(f"{where}: edge_margin_px cannot be negative")
        if not 0.0 <= self.min_confidence <= 1.0:
            raise TuningError(f"{where}: min_confidence must be in [0, 1]")

    @staticmethod
    def from_dict(raw: Mapping[str, Any], where: str = "ppe") -> "PpeTuning":
        data = dict(raw)
        if "required" in data:
            data["required"] = tuple(data["required"])
        return _from_dict(PpeTuning, data, where)


@dataclass(frozen=True)
class AfterHoursTuning:
    """Opening hours in site-local minutes past midnight, per weekday.

    A fixed UTC offset rather than an IANA zone on purpose: the box has no
    tzdata guarantee and India does not observe DST, so an offset is exact
    here and honestly wrong nowhere this product is sold. A site outside
    IST needs its own offset in this file, and a site that observes DST needs
    a real tz database, which is a change to make deliberately.
    """

    #: ``{"mon": [540, 1320], ...}`` -- open 09:00, close 22:00. A weekday
    #: absent from the map, or mapped to null, is closed all day.
    hours: Dict[str, Optional[List[int]]] = field(
        default_factory=lambda: {
            day: [540, 1320]
            for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
        }
    )
    #: ``YYYY-MM-DD`` dates the shop is shut regardless of the weekday map.
    holidays: Tuple[str, ...] = ()
    utc_offset_minutes: int = 330  # IST
    #: Staff cash up after the shutters come down.
    grace_after_close_s: float = 1800.0
    grace_before_open_s: float = 1800.0
    min_confidence: float = 0.5
    cooldown_s: float = 300.0

    _DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

    def validate(self, where: str = "after_hours") -> None:
        for day, window in self.hours.items():
            if day not in self._DAYS:
                raise TuningError(
                    f"{where}: {day!r} is not a weekday; use {list(self._DAYS)}"
                )
            if window is None:
                continue
            if len(window) != 2 or not 0 <= window[0] <= window[1] <= 1440:
                raise TuningError(
                    f"{where}.{day}: opening hours must be "
                    "[open_minute, close_minute] with 0 <= open <= close <= 1440"
                )
        for date in self.holidays:
            parts = date.split("-")
            if len(parts) != 3 or not all(p.isdigit() for p in parts):
                raise TuningError(f"{where}: holiday {date!r} is not YYYY-MM-DD")
        if not -720 <= self.utc_offset_minutes <= 840:
            raise TuningError(f"{where}: utc_offset_minutes out of range")
        if self.grace_after_close_s < 0 or self.grace_before_open_s < 0:
            raise TuningError(f"{where}: grace periods cannot be negative")
        if not 0.0 <= self.min_confidence <= 1.0:
            raise TuningError(f"{where}: min_confidence must be in [0, 1]")

    @staticmethod
    def from_dict(
        raw: Mapping[str, Any], where: str = "after_hours"
    ) -> "AfterHoursTuning":
        data = dict(raw)
        if "holidays" in data:
            data["holidays"] = tuple(data["holidays"])
        if "hours" in data:
            data["hours"] = {
                k: (None if v is None else [int(v[0]), int(v[1])])
                for k, v in data["hours"].items()
            }
        return _from_dict(AfterHoursTuning, data, where)


@dataclass(frozen=True)
class AttendanceTuning:
    """Attendance by face, and the honesty rules around it.

    The face model itself is not in this repository and is not in the
    inference path here (see `retail.IdentityMatcher`). What *is* here is the
    decision procedure applied to whatever a matcher returns, and it is
    deliberately reluctant: a punch nobody can put a name to is recorded as
    unidentified, for a person to resolve, rather than assigned to the nearest
    face in the gallery.
    """

    #: Maximum embedding distance to accept an identity. Smaller is stricter.
    max_distance: float = 0.42
    #: The runner-up must be at least this much further away. Two brothers on
    #: the same shift is not a hypothetical in a family business.
    min_margin: float = 0.06
    #: One person going through the door twice in a few seconds is one punch.
    repeat_lockout_s: float = 60.0
    min_confidence: float = 0.5
    inward: str = "forward"

    def validate(self, where: str = "attendance") -> None:
        if self.max_distance <= 0:
            raise TuningError(f"{where}: max_distance must be positive")
        if self.min_margin < 0:
            raise TuningError(f"{where}: min_margin cannot be negative")
        if self.repeat_lockout_s < 0:
            raise TuningError(f"{where}: repeat_lockout_s cannot be negative")
        if self.inward not in ("forward", "reverse"):
            raise TuningError(f"{where}: inward must be 'forward' or 'reverse'")
        if not 0.0 <= self.min_confidence <= 1.0:
            raise TuningError(f"{where}: min_confidence must be in [0, 1]")

    @staticmethod
    def from_dict(
        raw: Mapping[str, Any], where: str = "attendance"
    ) -> "AttendanceTuning":
        return _from_dict(AttendanceTuning, raw, where)


# ==========================================================================
# The site file
# ==========================================================================

_SECTIONS: Dict[str, Any] = {
    "non_scan": NonScanTuning,
    "footfall": FootfallTuning,
    "queue": QueueTuning,
    "shelf": ShelfTuning,
    "ppe": PpeTuning,
    "after_hours": AfterHoursTuning,
    "attendance": AttendanceTuning,
}

_META_KEYS = ("site_id", "revision", "updated_at", "updated_by", "note", "fingerprint")


@dataclass(frozen=True)
class SiteTuning:
    """One site's settings, plus the provenance of the last edit."""

    site_id: str
    revision: int = 1
    updated_at: str = ""
    updated_by: str = ""
    note: str = ""
    non_scan: NonScanTuning = field(default_factory=NonScanTuning)
    footfall: FootfallTuning = field(default_factory=FootfallTuning)
    queue: QueueTuning = field(default_factory=QueueTuning)
    shelf: ShelfTuning = field(default_factory=ShelfTuning)
    ppe: PpeTuning = field(default_factory=PpeTuning)
    after_hours: AfterHoursTuning = field(default_factory=AfterHoursTuning)
    attendance: AttendanceTuning = field(default_factory=AttendanceTuning)

    def __post_init__(self) -> None:
        if not self.site_id:
            raise TuningError("a site tuning needs a site_id")
        if self.revision < 1:
            raise TuningError(f"{self.site_id}: revision must be at least 1")
        for name in _SECTIONS:
            getattr(self, name).validate(f"{self.site_id}.{name}")

    # -- identity ----------------------------------------------------------

    def behaviour(self) -> Dict[str, Any]:
        """Only the fields that change what the box decides.

        The note, the author and the timestamp are excluded on purpose: an
        edit that only records *why* must not look like a behaviour change,
        or the load-time fingerprint check becomes noise people re-stamp
        without reading.
        """
        return {name: asdict(getattr(self, name)) for name in sorted(_SECTIONS)}

    @property
    def fingerprint(self) -> str:
        canonical = json.dumps(
            {"schema_version": SCHEMA_VERSION, "behaviour": self.behaviour()},
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]

    def stamped(
        self, *, updated_by: str, note: str, updated_at: str
    ) -> "SiteTuning":
        """The same settings, one revision on, with the edit attributed.

        Every screen that shows an incident shows the revision that produced
        it; this is where that number comes from, and refusing to accept an
        empty ``note`` is why the number is worth showing.
        """
        if not note.strip():
            raise TuningError(
                f"{self.site_id}: a tuning revision needs a note. Six weeks "
                "later, 'why is the window 6 seconds at this branch' is a "
                "question somebody has to answer to a shop owner."
            )
        if not updated_by.strip():
            raise TuningError(f"{self.site_id}: a tuning revision needs an author")
        return replace(
            self,
            revision=self.revision + 1,
            updated_by=updated_by,
            note=note,
            updated_at=updated_at,
        )

    # -- serialisation -----------------------------------------------------

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "site_id": self.site_id,
            "revision": self.revision,
            "updated_at": self.updated_at,
            "updated_by": self.updated_by,
            "note": self.note,
            "fingerprint": self.fingerprint,
        }
        out.update(self.behaviour())
        return out

    @staticmethod
    def from_dict(raw: Mapping[str, Any], where: str = "site") -> "SiteTuning":
        _reject_unknown(raw, list(_META_KEYS) + list(_SECTIONS), where)
        site_id = raw.get("site_id") or ""
        if not site_id:
            raise TuningError(f"{where}: missing site_id")
        sections = {
            name: cls.from_dict(raw.get(name, {}) or {}, f"{site_id}.{name}")
            for name, cls in _SECTIONS.items()
        }
        tuning = SiteTuning(
            site_id=site_id,
            revision=int(raw.get("revision", 1)),
            updated_at=str(raw.get("updated_at", "")),
            updated_by=str(raw.get("updated_by", "")),
            note=str(raw.get("note", "")),
            **sections,
        )
        recorded = raw.get("fingerprint")
        if recorded and recorded != tuning.fingerprint:
            raise TuningError(
                f"{site_id}: the recorded fingerprint {recorded!r} does not "
                f"match the settings in this file ({tuning.fingerprint!r}). "
                "Somebody changed a threshold without re-stamping the "
                "revision, which means incidents already filed against "
                f"revision {tuning.revision} were produced by different "
                "settings and cannot be defended. Re-stamp with "
                "SiteTuning.stamped(...) and say what changed."
            )
        return tuning


def migrate_raw(raw: Mapping[str, Any]) -> Dict[str, Any]:
    """Bring any supported tuning file forward to `SCHEMA_VERSION`.

    Migration is code with tests rather than a note telling an installer to
    hand-edit, because the files being migrated are on customer hardware in
    another state and nobody is going to hand-edit them.
    """
    data = dict(raw)
    version = int(data.pop("schema_version", 1))
    if version > SCHEMA_VERSION:
        raise TuningError(
            f"tuning file declares schema_version {version} but this build "
            f"understands at most {SCHEMA_VERSION}. A newer file on an older "
            "box is a downgrade nobody meant; update the box."
        )
    if version < 1:
        raise TuningError(f"tuning file declares an impossible schema_version {version}")

    if version == 1:
        data["sites"] = [_site_v1_to_v2(s) for s in (data.get("sites") or [])]
        version = 2

    data["schema_version"] = SCHEMA_VERSION
    return data


def _site_v1_to_v2(raw: Mapping[str, Any]) -> Dict[str, Any]:
    """One site from v1 to v2.

    v1 kept the correlation window in milliseconds, mirroring the app's
    `matchWindowMs`, and had no advisory mode at all -- every site named a
    cashier from its first hour. Both are fixed here, and the migration is
    deliberately conservative: a migrated site goes **back to advisory** until
    somebody has looked at its feed under the new matching. Silently carrying a
    v1 site straight into naming people would be a behaviour change nobody
    reviewed, applied to hardware in another district.
    """
    site = dict(raw)
    legacy = dict(site.get("non_scan", {}) or {})
    window_ms = legacy.pop("match_window_ms", None)
    if window_ms is not None:
        legacy["correlation_window_s"] = round(float(window_ms) / 1000.0, 3)
    tail_ms = legacy.pop("basket_tail_ms", None)
    if tail_ms is not None:
        legacy["basket_tail_s"] = round(float(tail_ms) / 1000.0, 3)
    lead_ms = legacy.pop("basket_lead_ms", None)
    if lead_ms is not None:
        legacy["basket_lead_s"] = round(float(lead_ms) / 1000.0, 3)
    legacy["advisory_only"] = True
    legacy["attribute_to_cashier"] = False
    site["non_scan"] = legacy
    note = str(site.get("note", ""))
    site["note"] = (
        note + " | migrated from tuning schema v1; returned to advisory mode "
        "because v1 had no advisory concept and nobody has reviewed this "
        "site's feed under the new matching."
    ).strip(" |")
    # The behaviour changed, so any fingerprint recorded against v1 is
    # meaningless. Dropping it is correct: keeping it would fail the load check
    # for a reason that is not the operator's fault.
    site.pop("fingerprint", None)
    return site


class TuningStore:
    """Every site's tuning, from one file.

    One file rather than one per site because a fleet engineer answering "which
    branches are still advisory" should not have to open eleven files, and
    because a per-site file is a per-site file somebody forgets to copy onto a
    replacement box.
    """

    def __init__(self, sites: Sequence[SiteTuning], *, source: str = "<memory>"):
        self.source = source
        self._sites: Dict[str, SiteTuning] = {}
        for site in sites:
            if site.site_id in self._sites:
                raise TuningError(f"{source}: duplicate site_id {site.site_id!r}")
            self._sites[site.site_id] = site

    def __len__(self) -> int:
        return len(self._sites)

    def __contains__(self, site_id: object) -> bool:
        return site_id in self._sites

    @property
    def site_ids(self) -> List[str]:
        return sorted(self._sites)

    def get(self, site_id: str) -> SiteTuning:
        try:
            return self._sites[site_id]
        except KeyError:
            raise TuningError(
                f"{self.source}: no tuning for site {site_id!r}; known sites "
                f"are {self.site_ids}. A site with no tuning is not a site "
                "running on defaults -- it is a site nobody commissioned, and "
                "running it on defaults would start naming its staff on day "
                "one."
            ) from None

    def advisory_sites(self) -> List[str]:
        """Sites still in advisory mode. The fleet's tuning backlog."""
        return sorted(
            s.site_id for s in self._sites.values() if s.non_scan.advisory_only
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "sites": [self._sites[i].to_dict() for i in self.site_ids],
        }

    @staticmethod
    def from_dict(raw: Mapping[str, Any], *, source: str = "<memory>") -> "TuningStore":
        migrated = migrate_raw(raw)
        _reject_unknown(migrated, ["schema_version", "sites"], source)
        entries = migrated.get("sites")
        if not isinstance(entries, list) or not entries:
            raise TuningError(f"{source}: 'sites' must be a non-empty list")
        return TuningStore(
            [SiteTuning.from_dict(e, source) for e in entries], source=source
        )

    @staticmethod
    def load(path: str) -> "TuningStore":
        import yaml  # deferred, exactly as pipeline/config.py defers it

        with open(path, "r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh)
        if not isinstance(raw, dict):
            raise TuningError(f"{path}: expected a mapping at the top level")
        return TuningStore.from_dict(raw, source=path)

    def dump(self, path: str) -> None:
        import yaml

        with open(path, "w", encoding="utf-8") as fh:
            yaml.safe_dump(self.to_dict(), fh, sort_keys=False, allow_unicode=True)
