"""A stand-in for the face gallery that is not in this repository.

`AttendanceRule` takes an `IdentityMatcher`: something that turns a track into
a name. A real one needs face detection, alignment, an embedding model and a
per-site gallery of *consenting* staff, none of which is here and none of which
can be run in CI.

`ScriptedIdentityMatcher` answers from a list, in the order distinct tracks
first ask. The list is the ground truth for the attendance tests -- it is a
statement of what the gallery would have returned, written by hand, so what the
tests measure is the rule's decision procedure: does it name somebody when the
distance is comfortable, and does it *refuse* to name somebody when the match is
far away or when two gallery entries are too close together to tell apart.

That refusal is the only thing worth testing here. Attendance drives pay: a
punch assigned to the wrong person docks one person's wages and credits
another's, it surfaces at the end of the month, and it surfaces because the
underpaid person noticed.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence

from pipeline.rules.retail import IdentityMatch
from pipeline.types import Track

__all__ = ["ScriptedIdentityMatcher"]


class ScriptedIdentityMatcher:
    """Returns the next scripted answer per distinct track, then `None`."""

    def __init__(self, answers: Sequence[Optional[IdentityMatch]]):
        self._answers: List[Optional[IdentityMatch]] = list(answers)
        self._by_track: Dict[int, Optional[IdentityMatch]] = {}
        self._next = 0
        self.queries = 0

    def match(self, camera_id: str, track: Track) -> Optional[IdentityMatch]:
        self.queries += 1
        if track.track_id in self._by_track:
            return self._by_track[track.track_id]
        answer = (
            self._answers[self._next] if self._next < len(self._answers) else None
        )
        self._next += 1
        self._by_track[track.track_id] = answer
        return answer
