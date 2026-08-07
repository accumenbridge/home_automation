"""What the pipeline tells the rest of the house, and how it gets there.

**Frames never leave the box.** `docs/architecture.md` puts edge vision in
Phase 6 with exactly that promise, and this module is where it is kept: an
`Event` has no pixels and no room for any. It carries boxes, labels, times and
a clip *identifier* -- the clip file stays on the local disk and is served, if
anyone asks, over the LAN. `test_pipeline.py` asserts that a serialised event
contains no bytes-valued field, so adding a thumbnail "just for the
notification" fails the suite rather than the audit.

The sinks are deliberately dumb. Deciding whether an event deserves a push
notification is hub policy (Rule 2's shape, one layer up): the vision box
reports what it saw, the hub decides what that means.
"""

from __future__ import annotations

import hashlib
import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Protocol

from pipeline.types import BBox

__all__ = [
    "EventKind",
    "Event",
    "EventSink",
    "MemorySink",
    "JsonlSink",
    "HttpSink",
    "FanOutSink",
]


class EventKind(str, Enum):
    #: A confirmed subject appeared on a camera. Informational; the hub
    #: usually does nothing with it, but it is the record that explains a clip.
    OBJECT_SEEN = "object_seen"
    #: A subject's foot point entered a named zone.
    ZONE_ENTERED = "zone_entered"
    #: A subject stayed inside a zone past the rule's dwell threshold.
    ZONE_DWELL = "zone_dwell"
    #: A subject left a zone it had entered.
    ZONE_EXITED = "zone_exited"
    #: A subject crossed a named line, with a direction.
    LINE_CROSSED = "line_crossed"
    #: A clip finished writing and is available at ``clip_path`` on the box.
    CLIP_READY = "clip_ready"
    #: The pipeline's own health: a stream dropped, a detector slowed down.
    #: Not a security event, and the hub must never alert on it.
    PIPELINE_STATUS = "pipeline_status"


@dataclass(frozen=True)
class Event:
    """One thing worth telling the hub about.

    ``ts`` is the pipeline's monotonic clock (orderable, comparable within one
    run) and ``wall_ts`` is unix seconds for a human. Both are present because
    an RK3588 without an RTC gets its wall clock minutes-to-years late, and an
    event whose only timestamp jumped is an event that cannot be correlated
    with the clip sitting next to it.
    """

    kind: EventKind
    camera_id: str
    ts: float
    wall_ts: float
    event_id: str = ""
    rule_id: Optional[str] = None
    track_id: Optional[int] = None
    label: Optional[str] = None
    score: Optional[float] = None
    box: Optional[BBox] = None
    zone: Optional[str] = None
    direction: Optional[str] = None
    dwell_s: Optional[float] = None
    clip_id: Optional[str] = None
    clip_path: Optional[str] = None
    detail: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.event_id:
            object.__setattr__(self, "event_id", self._derive_id())

    def _derive_id(self) -> str:
        """Deterministic id from the event's identity, not from a counter.

        The hub de-duplicates on this. A vision box that restarts mid-incident
        and re-reports must not produce a second notification, and a random
        uuid would guarantee one.
        """
        basis = "|".join(
            str(x)
            for x in (
                self.kind.value,
                self.camera_id,
                self.rule_id or "",
                self.track_id if self.track_id is not None else "",
                self.zone or "",
                self.direction or "",
                f"{self.ts:.3f}",
            )
        )
        return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "event_id": self.event_id,
            "kind": self.kind.value,
            "camera_id": self.camera_id,
            "ts": round(self.ts, 3),
            "wall_ts": round(self.wall_ts, 3),
        }
        optional = {
            "rule_id": self.rule_id,
            "track_id": self.track_id,
            "label": self.label,
            "score": None if self.score is None else round(self.score, 4),
            "box": None if self.box is None else [round(v, 1) for v in self.box.as_tuple()],
            "zone": self.zone,
            "direction": self.direction,
            "dwell_s": None if self.dwell_s is None else round(self.dwell_s, 2),
            "clip_id": self.clip_id,
            "clip_path": self.clip_path,
        }
        payload.update({k: v for k, v in optional.items() if v is not None})
        if self.detail:
            payload["detail"] = dict(self.detail)
        return payload

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))


class EventSink(Protocol):
    """Where events go. One method, on purpose.

    An implementation must not raise on a transient failure: the pipeline is
    the only thing standing between a camera and a burglary, and it does not
    stop because a hub is rebooting. Drop, count, carry on.
    """

    def emit(self, event: Event) -> None: ...

    def close(self) -> None: ...


class MemorySink:
    """Keeps events in a list. What the tests assert against."""

    def __init__(self) -> None:
        self.events: List[Event] = []

    def emit(self, event: Event) -> None:
        self.events.append(event)

    def close(self) -> None:
        pass

    def of_kind(self, kind: EventKind) -> List[Event]:
        return [e for e in self.events if e.kind is kind]


class JsonlSink:
    """Append-only newline-delimited JSON on the local disk.

    This is the record that survives the hub being down, and it is also the
    only forensic trail if somebody disputes what happened. Flushed on every
    event: an unflushed buffer is exactly the data you wanted when the power
    went out.
    """

    def __init__(self, path: str, *, max_bytes: int = 32 * 1024 * 1024):
        self.path = path
        self.max_bytes = max_bytes
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        self._fh = open(path, "a", encoding="utf-8")

    def emit(self, event: Event) -> None:
        self._rotate_if_needed()
        self._fh.write(event.to_json() + "\n")
        self._fh.flush()

    def _rotate_if_needed(self) -> None:
        try:
            if self._fh.tell() < self.max_bytes:
                return
        except (OSError, ValueError):  # pragma: no cover - closed handle
            return
        self._fh.close()
        os.replace(self.path, self.path + ".1")
        self._fh = open(self.path, "a", encoding="utf-8")

    def close(self) -> None:
        if not self._fh.closed:
            self._fh.close()


class HttpSink:
    """POSTs one JSON event to the hub on the LAN.

    Uses `urllib` rather than `requests` so the edge box has no HTTP dependency
    to keep patched. Failures are counted, never raised: the hub is not on the
    control path and it is not on the *seeing* path either.
    """

    def __init__(
        self,
        url: str,
        *,
        token: Optional[str] = None,
        timeout: float = 2.0,
        opener: Any = None,
    ):
        self.url = url
        self.token = token
        self.timeout = timeout
        #: Injectable for tests: any callable (request, timeout=...) -> response.
        self._opener = opener or urllib.request.urlopen
        self.delivered = 0
        self.failed = 0
        self.last_error: Optional[str] = None

    def emit(self, event: Event) -> None:
        body = event.to_json().encode("utf-8")
        request = urllib.request.Request(
            self.url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Veyviz-Event-Id": event.event_id,
                **({"Authorization": f"Bearer {self.token}"} if self.token else {}),
            },
        )
        try:
            response = self._opener(request, timeout=self.timeout)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            self.failed += 1
            self.last_error = f"{type(exc).__name__}: {exc}"
            return
        try:
            self.delivered += 1
        finally:
            close = getattr(response, "close", None)
            if close is not None:
                close()

    def close(self) -> None:
        pass


class FanOutSink:
    """Every event to every sink, and one broken sink does not stop the others."""

    def __init__(self, *sinks: EventSink):
        self.sinks = list(sinks)
        self.errors: List[str] = []

    def emit(self, event: Event) -> None:
        for sink in self.sinks:
            try:
                sink.emit(event)
            except Exception as exc:  # noqa: BLE001 - a sink must never win
                self.errors.append(f"{type(sink).__name__}: {exc}")

    def close(self) -> None:
        for sink in self.sinks:
            try:
                sink.close()
            except Exception as exc:  # noqa: BLE001
                self.errors.append(f"{type(sink).__name__}.close: {exc}")
