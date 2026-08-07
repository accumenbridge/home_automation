"""The rule set: the layer that decides what is worth telling somebody.

WHAT IS IN HERE
---------------
* `zones` -- the two general rules the vision skeleton shipped with, `ZoneRule`
  and `LineRule`, plus the `Rule` base class and the `RuleEngine` that drives
  them. This file used to be `pipeline/rules.py`; the retail rule set needed a
  package, a package named ``rules`` shadows a module named ``rules.py`` in the
  same directory, and for one week the package loaded the module by path to
  keep two concurrent workflows from colliding. That shim is gone: the module
  moved here, `pipeline/rules.py` no longer exists, and there is exactly one
  copy of `Rule` again.
* `nonscan` -- the till camera correlated against the POS transaction log. The
  first use case, the one that sells, and the one whose wrong answer is an
  accusation against a named person.
* `retail` -- footfall, queue length, shelf gaps, PPE, after-hours intrusion,
  attendance by face.
* `tuning` -- per-site settings, versioned, with the false-accusation trade-off
  written into the validation rather than into a comment.
* `clipping` -- the retrospective five-second cut, because a non-scan is
  decided when the basket closes and the footage it needs is already past.

Everything is re-exported here, so `from pipeline.rules import ZoneRule` --
which is what `pipeline/build.py` and `pipeline/pipeline.py` have always
written -- keeps meaning what it meant.
"""

from __future__ import annotations

from pipeline.rules.zones import LineRule, Rule, RuleEngine, ZoneRule
from pipeline.rules.clipping import RetroClip, RetroClipper
from pipeline.rules.kinds import RetailEventKind
from pipeline.rules.nonscan import (
    ItemPass,
    NonScanCorrelator,
    NonScanIncident,
    PosBasket,
    PosLineItem,
    ScanLineRule,
    SkewEstimator,
    TillOutcome,
    load_pos_baskets,
    parse_basket,
    price_unscanned,
)
from pipeline.rules.retail import (
    AfterHoursRule,
    AttendancePunch,
    AttendanceRule,
    FootfallBucket,
    FootfallCrossing,
    FootfallRule,
    IdentityMatch,
    IdentityMatcher,
    NullIdentityMatcher,
    PpeRule,
    QueueRule,
    ShelfGapRule,
)
from pipeline.rules.tuning import (
    SCHEMA_VERSION,
    AfterHoursTuning,
    AttendanceTuning,
    FootfallTuning,
    NonScanTuning,
    PpeTuning,
    QueueTuning,
    ShelfTuning,
    SiteTuning,
    TuningError,
    TuningStore,
    migrate_raw,
)

__all__ = [
    # the general rules, formerly pipeline/rules.py
    "Rule",
    "RuleEngine",
    "ZoneRule",
    "LineRule",
    # non-scan
    "ScanLineRule",
    "NonScanCorrelator",
    "NonScanIncident",
    "ItemPass",
    "PosBasket",
    "PosLineItem",
    "SkewEstimator",
    "TillOutcome",
    "load_pos_baskets",
    "parse_basket",
    "price_unscanned",
    # clips
    "RetroClipper",
    "RetroClip",
    # the rest of the rule set
    "FootfallRule",
    "FootfallCrossing",
    "FootfallBucket",
    "QueueRule",
    "ShelfGapRule",
    "PpeRule",
    "AfterHoursRule",
    "AttendanceRule",
    "AttendancePunch",
    "IdentityMatch",
    "IdentityMatcher",
    "NullIdentityMatcher",
    # tuning
    "SiteTuning",
    "TuningStore",
    "TuningError",
    "NonScanTuning",
    "FootfallTuning",
    "QueueTuning",
    "ShelfTuning",
    "PpeTuning",
    "AfterHoursTuning",
    "AttendanceTuning",
    "migrate_raw",
    "SCHEMA_VERSION",
    # events
    "RetailEventKind",
]
