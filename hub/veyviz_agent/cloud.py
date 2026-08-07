"""Outbound-only sync. It queues when the internet is gone, and it never blocks.

Everything Veyviz sends out of the house leaves through here: the monthly
report, a caretaker's visit log, an assurance heartbeat, a fleet rollout result.
Nothing comes back. There is no ``receive``, no poll, no inbound command
handler, and ``tests/test_cloud.py::test_cloud_cannot_actuate`` reads this
module's own AST to prove no call to ``agent.command`` exists anywhere in it.
That is rule 1 from the other side: control does not traverse the cloud, so the
cloud is not given a way to control anything.

WHY "NEVER BLOCKS" IS A STRUCTURAL CLAIM AND NOT A TUNING GOAL
---------------------------------------------------------------
:meth:`CloudModule.queue` appends to a deque and returns. That is the whole of
what a caller experiences. It does not open a socket, resolve a name, negotiate
TLS, take a lock that a network thread holds, or write to disk on the hot path
for telemetry. A module handing something to the cloud cannot be made slow by
the cloud being slow, because the two never meet.

The sending happens on a worker thread, woken by the injected clock. If the
worker is parked mid-handshake against an unreachable server, the agent's clock
thread is not in that call, so presence still evaluates, rules still fire and
the local API still switches lights. ``test_local_control_is_unaffected_while_
the_cloud_hangs`` proves exactly that: it parks the transport on an event and
switches a bedroom light while it is parked.

WHAT SURVIVES AN OUTAGE, AND WHAT DOES NOT
------------------------------------------
Not everything is worth keeping. Two classes:

* **Durable** -- alerts, reports, visit logs, heartbeats, fleet outcomes. These
  are written to the store on the way in, restored on boot, and never dropped
  to make room. A caretaker's visit that vanished because the ISP was down for
  a day is a record the customer was promised and did not get.
* **Droppable** -- telemetry. A power sample every two seconds is worth having
  and not worth a flash write each, so it lives in memory and the oldest ones
  are shed first when the queue fills. The store already has the full-resolution
  history locally; the cloud copy is a convenience.

:data:`DURABLE_PREFIXES` decides which is which, and an unrecognised kind is
treated as **durable**. Guessing wrong in that direction costs some flash;
guessing wrong the other way loses a record nobody knows is missing.

DELIVERY ORDER AND DUPLICATES
-----------------------------
Envelopes carry a monotonic id and are delivered in order. A batch that fails is
put back at the *front*, so the ordering the receiving end sees matches the
order the house produced -- an alert that arrives after its own resolution is
worse than one that arrives late. Ids are the receiver's idempotency key: a
batch that was accepted but whose acknowledgement was lost is re-sent, and the
receiver drops what it has already seen. At-least-once, in order, never lost.
"""

from __future__ import annotations

import http.client
import json
import logging
import ssl
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Deque, Dict, List, Mapping, Optional, Protocol, Sequence, Tuple

_LOG = logging.getLogger("veyviz.cloud")

__all__ = [
    "CloudModule",
    "Envelope",
    "Transport",
    "MemoryTransport",
    "HttpsTransport",
    "TransportError",
    "DURABLE_PREFIXES",
    "QUEUE_CONFIG_KEY",
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_FLUSH_INTERVAL_S",
    "DEFAULT_MAX_QUEUE",
    "DEFAULT_BACKOFF_S",
]

#: Kinds that must survive a reboot and must never be shed under pressure.
#: Matched as prefixes so a module can namespace freely: ``guardian.visit`` and
#: ``guardian.condition_record`` are both covered by ``guardian.``.
DURABLE_PREFIXES: Tuple[str, ...] = (
    "alert",
    "notify",
    "report",
    "assurance",
    "guardian",
    "fleet",
    "billing",
    "provision",
    "vitals",
)

#: Kinds that are nice to have and not worth flash writes. Everything under
#: these is dropped oldest-first when the queue is full.
DROPPABLE_PREFIXES: Tuple[str, ...] = ("telemetry", "state", "sample", "energy.sample")

#: Where the durable queue is parked across a reboot.
QUEUE_CONFIG_KEY = "cloud.queue"

#: Envelopes per POST. Big enough that a day of backlog clears in a few
#: requests, small enough that one failure does not re-send a megabyte.
DEFAULT_BATCH_SIZE = 64

#: How often the clock pokes the worker. Not a latency target: an alert pokes it
#: immediately. This is the floor for "nothing much happened".
DEFAULT_FLUSH_INTERVAL_S = 30.0

#: Envelopes held before droppable ones start being shed. Roughly a day of
#: telemetry plus a lot of headroom for durable records.
DEFAULT_MAX_QUEUE = 5000

#: Reconnect backoff, seconds. Ends at fifteen minutes: a house whose broadband
#: has been out since morning should not be retrying every thirty seconds all
#: day, and the local hub does not need the cloud to do its job.
DEFAULT_BACKOFF_S: Tuple[float, ...] = (5.0, 15.0, 60.0, 300.0, 900.0)


class TransportError(RuntimeError):
    """The cloud could not be reached, or refused what it was sent."""


def _is_durable(kind: str) -> bool:
    """Does this kind survive a reboot and refuse to be shed?

    An unrecognised kind is durable. Losing a record nobody realised was
    droppable is the failure that produces "you told me you were watching".
    """
    name = str(kind)
    for prefix in DROPPABLE_PREFIXES:
        if name == prefix or name.startswith(prefix + "."):
            return False
    for prefix in DURABLE_PREFIXES:
        if name == prefix or name.startswith(prefix + "."):
            return True
    return True


def _jsonable(value: Any) -> Any:
    """JSON rendering of a payload, with anything unrepresentable dropped.

    Same rule as everywhere else in the hub: a value that cannot be represented
    is not silently coerced into one that can. ``UNAVAILABLE`` becomes ``None``
    and the receiving end sees a null, not a zero.
    """
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if value == value and abs(value) != float("inf") else None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v) for v in value]
    as_dict = getattr(value, "as_dict", None)
    if callable(as_dict):
        try:
            return _jsonable(as_dict())
        except Exception:  # pragma: no cover - a bad payload is not fatal
            return None
    enum_value = getattr(value, "value", None)
    if isinstance(enum_value, (str, int, float, bool)):
        return enum_value
    return None


@dataclass
class Envelope:
    """One thing on its way out of the house.

    Attributes:
        id: monotonic per hub. The receiver's idempotency key.
        kind: dotted name, e.g. ``"guardian.visit"``.
        payload: JSON-shaped body.
        at: when the house produced it, from the injected clock. Never when it
            was sent -- an alert's timestamp is a fact about the house, not
            about the ISP.
        durable: see the module docstring.
        attempts: how many times delivery has been tried.
    """

    id: int
    kind: str
    payload: Dict[str, Any]
    at: Optional[datetime] = None
    durable: bool = True
    attempts: int = 0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "at": self.at.isoformat() if self.at is not None else None,
            "payload": _jsonable(self.payload),
            "attempts": self.attempts,
        }

    @classmethod
    def from_dict(cls, record: Mapping[str, Any]) -> "Envelope":
        at = record.get("at")
        if isinstance(at, str):
            try:
                at = datetime.fromisoformat(at)
            except ValueError:  # pragma: no cover - a corrupt row, not a crash
                at = None
        kind = str(record.get("kind") or "unknown")
        payload = record.get("payload")
        return cls(
            id=int(record.get("id") or 0),
            kind=kind,
            payload=dict(payload) if isinstance(payload, Mapping) else {},
            at=at if isinstance(at, datetime) else None,
            durable=_is_durable(kind),
            attempts=int(record.get("attempts") or 0),
        )


class Transport(Protocol):
    """Whatever actually carries a batch out of the house.

    Implementations may block for as long as the network makes them. They are
    only ever called from the cloud module's worker, never from a caller of
    :meth:`CloudModule.queue`, and never from the agent's clock thread.
    """

    def send(self, batch: Sequence[Envelope]) -> bool: ...


class MemoryTransport:
    """A transport that keeps what it was given, and can be taken away.

    Not only a test double -- a site with no cloud subscription runs one of
    these with ``accepting=False`` and a small queue, so the hub behaves
    identically and nothing is pretending to be delivered.

    Args:
        accepting: whether the cloud is reachable right now.
        fail_after: accept this many envelopes, then start refusing. Used to
            take the cloud away in the middle of a batch.
        block: an event the transport waits on before answering, for proving
            that a hanging cloud does not hang the house.
    """

    def __init__(
        self,
        *,
        accepting: bool = True,
        fail_after: Optional[int] = None,
        block: Optional[threading.Event] = None,
    ) -> None:
        self.accepting = bool(accepting)
        self.fail_after = fail_after
        self.block = block
        self.delivered: List[Envelope] = []
        self.batches: List[List[Envelope]] = []
        self.calls = 0
        #: Set as soon as a send is entered. Lets a test know the worker is
        #: genuinely parked inside the transport rather than merely scheduled.
        self.entered = threading.Event()

    def send(self, batch: Sequence[Envelope]) -> bool:
        self.calls += 1
        self.entered.set()
        if self.block is not None:
            self.block.wait()
        if not self.accepting:
            raise TransportError("no route to the cloud")
        if self.fail_after is not None and len(self.delivered) >= self.fail_after:
            self.accepting = False
            raise TransportError("the cloud went away mid-batch")
        self.batches.append(list(batch))
        self.delivered.extend(batch)
        return True

    def take_the_cloud_away(self) -> None:
        self.accepting = False

    def bring_the_cloud_back(self) -> None:
        self.accepting = True
        # Clearing the trip point too: "the line is back" means the next send
        # works, not that it fails again for the same reason it failed before.
        self.fail_after = None

    def ids(self) -> List[int]:
        return [envelope.id for envelope in self.delivered]


class HttpsTransport:
    """POSTs a batch of envelopes as JSON over TLS. The production transport.

    Args:
        host: cloud hostname.
        path: endpoint path.
        token: bearer token issued at provisioning.
        port: TCP port.
        timeout_s: connect and read timeout. Short on purpose -- a request that
            has not answered in this long is not going to, and the worker's time
            is better spent backing off than waiting.
        context: TLS context. Defaults to the system trust store with
            certificate and hostname verification on. There is no flag here to
            turn either off, because the one place that flag ever gets used is a
            production site somebody was debugging at 2am.

    Constructing one of these opens nothing. The socket is made inside
    :meth:`send`, on the worker thread, and closed before it returns.
    """

    def __init__(
        self,
        host: str,
        path: str = "/v1/ingest",
        *,
        token: Optional[str] = None,
        port: int = 443,
        timeout_s: float = 10.0,
        context: Optional[ssl.SSLContext] = None,
    ) -> None:
        self.host = host
        self.path = path
        self.token = token
        self.port = int(port)
        self.timeout_s = float(timeout_s)
        self.context = context or ssl.create_default_context()

    def send(self, batch: Sequence[Envelope]) -> bool:
        body = json.dumps(
            {"envelopes": [envelope.as_dict() for envelope in batch]},
            separators=(",", ":"),
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        connection = http.client.HTTPSConnection(
            self.host, self.port, timeout=self.timeout_s, context=self.context
        )
        try:
            connection.request("POST", self.path, body=body, headers=headers)
            response = connection.getresponse()
            response.read()
            if 200 <= response.status < 300:
                return True
            raise TransportError(f"cloud returned HTTP {response.status}")
        except (OSError, http.client.HTTPException) as exc:
            raise TransportError(f"{type(exc).__name__}: {exc}") from exc
        finally:
            connection.close()


class CloudModule:
    """Outbound sync, as an agent module. Registered as ``"cloud"``.

    Other modules find it duck-typed, by looking for something with a callable
    ``queue`` -- ``guardian`` and ``assurance`` both do -- so the hub has no
    import edge pointing at the cloud from anywhere that matters.

    Args:
        transport: how a batch leaves. ``None`` means no cloud is configured:
            envelopes still queue (bounded), so the moment a transport is set
            the backlog goes out, and nothing was silently discarded meanwhile.
        batch_size: envelopes per send.
        flush_interval_s: how often the clock pokes the worker.
        max_queue: envelopes held before droppable ones are shed.
        backoff_s: retry schedule after a failure.
        worker: run a background sender thread. ``False`` makes :meth:`flush`
            synchronous and is what tests use, so a deterministic clock stays
            deterministic.
    """

    #: Injected by ``agent.register``.
    agent: Any = None

    def __init__(
        self,
        *,
        transport: Optional[Transport] = None,
        batch_size: int = DEFAULT_BATCH_SIZE,
        flush_interval_s: float = DEFAULT_FLUSH_INTERVAL_S,
        max_queue: int = DEFAULT_MAX_QUEUE,
        backoff_s: Sequence[float] = DEFAULT_BACKOFF_S,
        worker: bool = True,
    ) -> None:
        self.transport = transport
        self.batch_size = max(1, int(batch_size))
        self.flush_interval_s = float(flush_interval_s)
        self.max_queue = max(1, int(max_queue))
        self.backoff_s = tuple(float(value) for value in backoff_s) or DEFAULT_BACKOFF_S
        self.use_worker = bool(worker)

        self._pending: Deque[Envelope] = deque()
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._idle = threading.Event()
        self._idle.set()
        self._stopping = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._timer: Any = None
        self._next_id = 1
        self._failures = 0
        self._skip_ticks = 0

        #: Delivery bookkeeping the diagnostics page and the tests both read.
        self.delivered = 0
        self.dropped = 0
        self.online = False
        self.last_error: Optional[str] = None
        self.last_success_at: Optional[datetime] = None
        self.last_attempt_at: Optional[datetime] = None

    # -------------------------------------------------------- module protocol

    def start(self) -> None:
        """Restore the durable backlog and start the sender.

        The backlog is restored *before* the worker starts, so a hub that
        rebooted mid-outage sends the oldest record first rather than
        interleaving it with whatever happened during boot.
        """
        self._restore()
        agent = self.agent
        if agent is not None and self.flush_interval_s > 0:
            # The clock decides the cadence. The worker does the waiting, and it
            # waits on an event rather than on a duration, so nothing in this
            # module reads wall time.
            self._timer = agent.every(
                self.flush_interval_s, self._poke, name="cloud-flush"
            )
        if self.use_worker and self._thread is None:
            self._stopping.clear()
            self._thread = threading.Thread(
                target=self._run, name="veyviz-cloud", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        """Stop the sender. Does not flush.

        A shutdown that tried to drain the queue would block the hub's teardown
        on a network that is very possibly the reason it is shutting down. The
        durable half is already on disk; it goes out after the next boot.
        """
        self._stopping.set()
        self._wake.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=5.0)
            self._thread = None
        agent = self.agent
        if self._timer is not None and agent is not None:
            try:
                agent.clock.cancel(self._timer)
            except Exception:  # pragma: no cover - teardown must not raise
                pass
            self._timer = None

    # NOTE: there is deliberately **no** ``on_state`` hook on this class.
    #
    # Two reasons, and the second is the load-bearing one. First, forwarding
    # every state push would put an append on the hottest path in the hub for
    # the benefit of a remote dashboard, when the store already holds the same
    # history locally at full resolution. Second, and this is the rule: the
    # agent fans every state push out to every module that has an ``on_state``,
    # and a device state push is the *reply* half of a control operation -- the
    # relay closing and saying so. A hook here would put a frame belonging to
    # this module inside the path a customer's thumb is waiting on, which is
    # exactly what ``test_no_control_path_touches_cloud`` traces for and refuses.
    #
    # A site that wants live telemetry off-site calls :meth:`queue` with a
    # ``telemetry.*`` kind, on its own schedule, at its own rate.

    # ------------------------------------------------------- THE WAY OUT

    def queue(self, kind: str, payload: Mapping[str, Any]) -> Envelope:
        """Hand something to the cloud. **Appends and returns. Nothing else.**

        This is the method the rest of the hub knows about -- ``guardian`` and
        ``assurance`` find it by looking for a module with a callable ``queue``.
        It performs no I/O and takes no lock the network holds, so a caller
        cannot be delayed by the cloud being slow, unreachable or absent.

        Args:
            kind: dotted name. Decides durability -- see :data:`DURABLE_PREFIXES`.
            payload: JSON-shaped body. Copied, so the caller may keep mutating
                its own dict.

        Returns:
            The queued :class:`Envelope`.
        """
        durable = _is_durable(kind)
        envelope = Envelope(
            id=0,
            kind=str(kind),
            payload=dict(payload or {}),
            at=self._now(),
            durable=durable,
        )
        with self._lock:
            envelope.id = self._next_id
            self._next_id += 1
            self._pending.append(envelope)
            self._shed_locked()
        if durable:
            # One flash write per durable record, off any control path: nothing
            # a customer is watching goes through here.
            self._persist()
        self._idle.clear()
        self._wake.set()
        return envelope

    #: The verb reads better at some call sites. Same method.
    publish = queue

    def send(self, notification: Any) -> bool:
        """``notify.Pusher``: queue a notification for delivery off-site.

        Always returns True, and that is not optimism. The notification is
        durably queued; whether a phone in another state has it yet is not
        something the hub can know or should wait for. Returning False would
        make ``notify`` treat a working handoff as a failed push and spend the
        customer's monthly budget on it.
        """
        payload = _jsonable(notification)
        if not isinstance(payload, dict):
            payload = {"message": str(getattr(notification, "message", notification))}
        self.queue("notify.push", payload)
        return True

    # ------------------------------------------------------------- the sender

    def flush(self) -> int:
        """Send one batch. Returns how many envelopes were delivered.

        Safe to call from anywhere, but it is the *worker* that calls it in
        production. Calling it directly is how the tests keep a virtual clock
        deterministic, and how a diagnostics page offers a "try now" button.
        """
        if self.transport is None:
            return 0
        with self._lock:
            batch = list(self._pending)[: self.batch_size]
        if not batch:
            self._idle.set()
            return 0

        self.last_attempt_at = self._now()
        for envelope in batch:
            envelope.attempts += 1
        try:
            accepted = bool(self.transport.send(batch))
        except Exception as exc:
            self._on_failure(f"{type(exc).__name__}: {exc}")
            return 0
        if not accepted:
            self._on_failure("transport declined the batch")
            return 0

        with self._lock:
            # Remove exactly what was sent, from the front. Anything queued
            # while the send was in flight stays where it is -- it has not been
            # delivered, and dropping it here is how a record disappears.
            for envelope in batch:
                if self._pending and self._pending[0] is envelope:
                    self._pending.popleft()
                else:  # pragma: no cover - only if a caller mutated the deque
                    try:
                        self._pending.remove(envelope)
                    except ValueError:
                        pass
            empty = not self._pending
        self.delivered += len(batch)
        self.online = True
        self.last_error = None
        self.last_success_at = self.last_attempt_at
        self._failures = 0
        self._skip_ticks = 0
        if any(envelope.durable for envelope in batch):
            self._persist()
        if empty:
            self._idle.set()
        else:
            self._wake.set()
        return len(batch)

    def flush_all(self, *, limit: int = 1000) -> int:
        """Drain the queue, one batch at a time, stopping on the first failure.

        ``limit`` bounds the loop so a transport that accepts a batch and then
        re-queues it cannot spin forever.
        """
        total = 0
        for _ in range(limit):
            sent = self.flush()
            if sent == 0:
                break
            total += sent
        return total

    def _on_failure(self, reason: str) -> None:
        """Record a failure and back off. Nothing is dropped."""
        self.online = False
        self.last_error = reason
        self._failures += 1
        index = min(self._failures - 1, len(self.backoff_s) - 1)
        # Backoff is counted in clock pokes rather than in seconds slept, so the
        # module never blocks on a duration and a virtual clock can drive it.
        interval = self.flush_interval_s or 1.0
        self._skip_ticks = max(0, int(self.backoff_s[index] / interval))
        self._idle.set()
        _LOG.warning("cloud send failed (%s); %d queued", reason, self.pending)

    def _poke(self) -> None:
        """Clock tick: let the worker have a go, unless we are backing off."""
        if self._skip_ticks > 0:
            self._skip_ticks -= 1
            return
        self._idle.clear()
        self._wake.set()
        if not self.use_worker:
            # No worker thread: the clock tick is the sender. Still off any
            # control path -- this runs on the agent's periodic timer.
            self.flush()

    def _run(self) -> None:
        """The worker. Waits on an event, never on a duration."""
        while not self._stopping.is_set():
            self._wake.wait()
            self._wake.clear()
            if self._stopping.is_set():
                return
            try:
                while self.flush() > 0 and not self._stopping.is_set():
                    pass
            except Exception:  # pragma: no cover - the worker must not die
                _LOG.exception("cloud worker error")
            self._idle.set()

    def wait_idle(self, timeout: float = 5.0) -> bool:
        """Block until the worker has nothing left to try. Tests only.

        Not used by the hub. It exists so a test can synchronise on the worker
        without sleeping, which would be both slow and a wall-clock read.
        """
        return self._idle.wait(timeout)

    # ------------------------------------------------------------ the backlog

    @property
    def pending(self) -> int:
        with self._lock:
            return len(self._pending)

    def pending_envelopes(self) -> List[Envelope]:
        with self._lock:
            return list(self._pending)

    def pending_ids(self) -> List[int]:
        return [envelope.id for envelope in self.pending_envelopes()]

    def _shed_locked(self) -> None:
        """Make room, oldest droppable first. Durable records are never shed.

        Called with the lock held. If the queue is full of durable records the
        queue simply grows: a hub with ten thousand undelivered alerts has a
        problem that dropping them would hide rather than fix.
        """
        while len(self._pending) > self.max_queue:
            victim = None
            for envelope in self._pending:
                if not envelope.durable:
                    victim = envelope
                    break
            if victim is None:
                return
            self._pending.remove(victim)
            self.dropped += 1

    def _persist(self) -> None:
        """Park the durable half of the queue in the store.

        Droppable envelopes are not written: a telemetry sample is not worth an
        SD-card write, and the local store already has the reading at full
        resolution.
        """
        store = getattr(self.agent, "store", None)
        if store is None:
            return
        with self._lock:
            records = [
                envelope.as_dict() for envelope in self._pending if envelope.durable
            ]
        try:
            store.put_config(QUEUE_CONFIG_KEY, records)
        except Exception:  # pragma: no cover - a full disk must not lose the queue
            _LOG.exception("could not persist the cloud queue")

    def _restore(self) -> None:
        """Reload the durable backlog written before the last reboot."""
        store = getattr(self.agent, "store", None)
        if store is None:
            return
        try:
            records = store.get_config(QUEUE_CONFIG_KEY, [])
        except Exception:  # pragma: no cover
            return
        if not isinstance(records, list):
            return
        restored: List[Envelope] = []
        for record in records:
            if isinstance(record, Mapping):
                try:
                    restored.append(Envelope.from_dict(record))
                except Exception:  # pragma: no cover - one bad row, not all
                    _LOG.warning("dropping an unreadable queued envelope")
        if not restored:
            return
        with self._lock:
            # Restored records go in front: they are older than anything this
            # boot has produced, and order is part of the contract.
            for envelope in reversed(restored):
                self._pending.appendleft(envelope)
            self._next_id = max(self._next_id, max(e.id for e in restored) + 1)
        self._idle.clear()
        _LOG.info("restored %d queued envelope(s) from the store", len(restored))

    # -------------------------------------------------------------- reporting

    def snapshot(self) -> Dict[str, Any]:
        """What the diagnostics page says about the cloud link."""
        with self._lock:
            durable = sum(1 for envelope in self._pending if envelope.durable)
            total = len(self._pending)
        return {
            "configured": self.transport is not None,
            "online": self.online,
            "pending": total,
            "pending_durable": durable,
            "delivered": self.delivered,
            "dropped": self.dropped,
            "last_error": self.last_error,
            "last_success_at": self.last_success_at,
            "last_attempt_at": self.last_attempt_at,
            "backoff_ticks": self._skip_ticks,
        }

    def _now(self) -> Optional[datetime]:
        clock = getattr(self.agent, "clock", None)
        return clock.now if clock is not None else None

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<CloudModule pending={self.pending} delivered={self.delivered} "
            f"online={self.online}>"
        )
