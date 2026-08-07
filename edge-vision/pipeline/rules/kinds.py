"""Event kinds the retail rule set adds to the pipeline's vocabulary.

`pipeline/events.py` owns `EventKind` and this package does not edit it. That
file is the seam between the vision box and the hub, and a second workflow is
writing against it; adding members there from here would be a silent collision.

`RetailEventKind` is a ``str``-valued ``Enum`` exactly like `EventKind`, so an
`Event` carrying one serialises, hashes and de-duplicates identically -- the
only thing `Event` ever does with ``kind`` is read ``.value``. Nothing else in
the pipeline switches on the enum *type*.

This is a deliberate extension point, not a permanent arrangement: these
members belong in `EventKind` and `docs/phase-6-review.md` records that as
follow-up work for whoever owns that file.
"""

from __future__ import annotations

from enum import Enum

__all__ = ["RetailEventKind"]


class RetailEventKind(str, Enum):
    #: One object crossed the scan zone at a till, in the counted direction.
    #: Informational on its own -- it becomes evidence only after the POS log
    #: for the same basket arrives.
    ITEM_PASS = "item_pass"
    #: A basket closed with more items seen than rung. The one that sells, and
    #: the one that can ruin a cashier's week if it is wrong.
    NON_SCAN = "non_scan"
    #: A till the box could not judge, with the reason. Emitted *instead of*
    #: an incident, never alongside one: a shop with a broken POS export is not
    #: a shop full of thieves and must never be presented as one.
    NON_SCAN_UNJUDGED = "non_scan_unjudged"
    #: A person crossed the counted door line.
    FOOTFALL_CROSSED = "footfall_crossed"
    #: The queue in a zone stayed at or above its threshold long enough to be
    #: worth telling a manager about.
    QUEUE_LONG = "queue_long"
    #: ...and came back down again.
    QUEUE_CLEARED = "queue_cleared"
    #: A shelf face has been showing a gap for longer than the persist time,
    #: with nobody standing in front of it.
    SHELF_GAP = "shelf_gap"
    #: ...and the gap is gone.
    SHELF_RESTOCKED = "shelf_restocked"
    #: A person in a PPE-required zone without the required item, past grace.
    PPE_VIOLATION = "ppe_violation"
    #: Movement inside the premises outside declared opening hours.
    AFTER_HOURS_MOTION = "after_hours_motion"
    #: A staff in/out event at the staff door. May be unidentified, and an
    #: unidentified punch is reported as such rather than guessed at.
    ATTENDANCE_PUNCH = "attendance_punch"
