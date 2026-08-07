"""One till lane, wired: the scan line, the retrospective buffer, the correlator.

WHY THIS FILE EXISTS
--------------------
`ScanLineRule` produces `ItemPass` records and `NonScanCorrelator` consumes
them, but until now nothing in the shipped package joined the two. The only
code that did was the driving loop inside `tests/fixtures/scenes.py` — which
means the whole non-scan feature was exercised end to end *only* by the tests,
and a real box running `python -m pipeline` would have counted item passes and
thrown every one of them away.

Three things have to happen every frame and all three are easy to forget:

1. the frame goes into the retrospective buffer, because a non-scan is decided
   when the basket closes and the footage it needs is already a minute past;
2. the passes the scan line produced this frame are drained and handed to the
   correlator, *in order*;
3. a stream gap is reported to the correlator as well as to the rule, because
   the two make different use of it — the rule taints the passes that follow,
   the correlator declines to judge any basket that contains one.

`TillLane` is a `PipelineObserver`, so `CameraPipeline` drives all three and
there is no second loop to keep in step with the first.

WHAT IT DELIBERATELY DOES NOT DO
--------------------------------
It does not fetch baskets. A POS export arrives over a network share, an FTP
drop or a vendor API, differently at every till in the country, and inventing
one of those here would be inventing a shop. `ingest_basket()` is the door, and
`docs/phase-5-review.md` records the POS feed as the piece that needs a real
till rather than more code.
"""

from __future__ import annotations

from typing import Iterable, List, Optional, Sequence

from pipeline.events import Event
from pipeline.rules.clipping import RetroClipper
from pipeline.rules.nonscan import (
    NonScanCorrelator,
    PosBasket,
    ScanLineRule,
    TillOutcome,
)
from pipeline.pipeline import PipelineObserver
from pipeline.types import Frame

__all__ = ["TillLane"]


class TillLane(PipelineObserver):
    """The scan line of one till, joined to that till's correlator."""

    def __init__(
        self,
        rule: ScanLineRule,
        correlator: NonScanCorrelator,
        *,
        clipper: Optional[RetroClipper] = None,
    ):
        if rule.till_id != correlator.till_id:
            # The one arithmetic error in this feature that produces confident,
            # plausible, entirely fictitious incidents. Refuse it at build time.
            raise ValueError(
                f"scan line {rule.rule_id!r} watches till {rule.till_id!r} but "
                f"its correlator is for till {correlator.till_id!r}. Judging "
                "one lane's items against the neighbour's baskets accuses "
                "whoever happens to be on the other till."
            )
        self.rule = rule
        self.correlator = correlator
        self.clipper = clipper
        #: Passes drained from the rule since this lane was built. A lane whose
        #: count is zero after a shift is a camera pointed at the wrong thing,
        #: and it looks exactly like an honest till from every other angle.
        self.passes_seen = 0
        self.gaps_seen = 0
        self.baskets_seen = 0

    # -- the frame loop ----------------------------------------------------

    def on_frame(
        self, camera_id: str, frame: Frame, wall_ts: float
    ) -> Sequence[Event]:
        if self.clipper is not None:
            self.clipper.observe(frame)
        drained = self.rule.drain()
        if drained:
            self.passes_seen += len(drained)
            self.correlator.observe_passes(drained)
        return ()

    def on_stream_gap(self, camera_id: str, frame: Frame, wall_ts: float) -> None:
        # The rule is told by the pipeline, because it is in the rule set. The
        # correlator is not a rule and is told here. Both need it and for
        # different reasons; see the module docstring.
        self.gaps_seen += 1
        self.correlator.note_stream_gap(wall_ts)

    # -- the POS side ------------------------------------------------------

    def ingest_basket(self, basket: PosBasket) -> List[Event]:
        """Hand one closed basket to the correlator. Returns what it decided.

        Usually nothing: a basket is held until the *next* one opens, because
        the fifteen-second bagging tail reaches into the next customer.
        """
        self.baskets_seen += 1
        return _events(self.correlator.ingest_basket(basket))

    def ingest_baskets(self, baskets: Iterable[PosBasket]) -> List[Event]:
        events: List[Event] = []
        for basket in baskets:
            events.extend(self.ingest_basket(basket))
        return events

    def sweep(self, now_wall: float) -> List[Event]:
        """Retire passes no basket ever claimed. Call on a timer.

        An orphan pass is the loudest available signal that the POS export at
        this till has stopped, and the failure it prevents is the ugly one: a
        till whose export died at lunchtime looks, from the camera alone, like
        an afternoon of solid theft.
        """
        return _events(self.correlator.sweep(now_wall))

    def flush(self) -> List[Event]:
        """Settle everything still held. End of shift, or shutdown."""
        return _events(self.correlator.flush())

    # -- health ------------------------------------------------------------

    def stats(self) -> dict:
        return {
            "till_id": self.rule.till_id,
            "passes_seen": self.passes_seen,
            "passes_below_score": self.rule.below_score,
            "reverse_crossings": self.rule.reverse_crossings,
            "lockout_suppressed": self.rule.lockout_suppressed,
            "gaps_seen": self.gaps_seen,
            "baskets_seen": self.baskets_seen,
            "calibrated": self.correlator.skew.calibrated,
            "calibration_failures": self.correlator.calibration_failures,
            "clips_written": 0 if self.clipper is None else self.clipper.clips_written,
            "clip_cuts_missed": 0 if self.clipper is None else self.clipper.cuts_missed,
        }


def _events(outcomes: Sequence[TillOutcome]) -> List[Event]:
    """Incidents and refusals as events; a clean basket produces neither.

    A clean basket is deliberately silent. It is the ordinary case, it is most
    of them, and a journal with one event per honest customer is a journal
    nobody greps.
    """
    events: List[Event] = []
    for outcome in outcomes:
        if outcome.incident is not None:
            events.append(outcome.incident.to_event())
        unjudged = outcome.to_event()
        if unjudged is not None:
            events.append(unjudged)
    return events
