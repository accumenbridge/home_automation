"""Tests for :mod:`veyviz_agent.cloud`.

The contract asks for one thing here above everything else: prove the queueing
by taking the cloud away in the middle of an operation, and show that local
control is unaffected and nothing was lost. That is
``test_the_cloud_goes_away_mid_batch_and_nothing_is_lost``, and its companion
``test_local_control_is_unaffected_while_the_cloud_hangs``, which parks the
transport inside a send -- on a real thread, with a real lock held -- and
switches a bedroom light while it is parked.

"Nothing was lost" is checked as a set equality on envelope ids rather than a
count, because a queue that loses one record and duplicates another has the
right count and the wrong content, and the wrong content here is a caretaker's
visit that never made it to the family.

No test sleeps and no test reads wall time. The two threaded tests synchronise
on :class:`threading.Event` so they are deterministic rather than merely
usually-passing. One test connects a socket -- to a closed port on 127.0.0.1,
to prove :class:`HttpsTransport` turns a refused connection into a
:class:`TransportError` rather than letting an ``OSError`` escape into the
worker. Nothing here reaches the internet.
"""

from __future__ import annotations

import ast
import heapq
import socket
import ssl
import sys
import threading
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import pytest

from sim.esphome_api import APIClient, APIServer, DeviceInfo, EntityKind
from veyviz_agent import cloud as cloud_module
from veyviz_agent.agent import VeyvizAgent
from veyviz_agent.api import ApiModule
from veyviz_agent.clock import IST
from veyviz_agent.cloud import (
    DEFAULT_BACKOFF_S,
    QUEUE_CONFIG_KEY,
    CloudModule,
    Envelope,
    HttpsTransport,
    MemoryTransport,
    TransportError,
    _is_durable,
)
from veyviz_agent.store import Store

START = datetime(2025, 6, 10, 20, 30, 0, tzinfo=IST)


# ---------------------------------------------------------------------- clock


class _Timer:
    __slots__ = ("callback", "period", "cancelled", "name")

    def __init__(
        self, callback: Callable[[], None], period: Optional[float], name: str
    ) -> None:
        self.callback = callback
        self.period = period
        self.cancelled = False
        self.name = name


class FakeClock:
    """Discrete-event virtual time satisfying :class:`veyviz_agent.clock.Clock`."""

    def __init__(self, start: datetime = START) -> None:
        self._now = start
        self._heap: List[Tuple[datetime, int, _Timer]] = []
        self._seq = 0

    @property
    def now(self) -> datetime:
        return self._now

    def every(
        self, period: float, callback: Callable[[], None], *, name: str = ""
    ) -> _Timer:
        return self._schedule(period, callback, period, name)

    def after(
        self, delay: float, callback: Callable[[], None], *, name: str = ""
    ) -> _Timer:
        return self._schedule(delay, callback, None, name)

    def cancel(self, handle: Any) -> None:
        if handle is not None:
            handle.cancelled = True

    def _schedule(
        self,
        delay: float,
        callback: Callable[[], None],
        period: Optional[float],
        name: str,
    ) -> _Timer:
        timer = _Timer(callback, period, name)
        self._seq += 1
        heapq.heappush(
            self._heap, (self._now + timedelta(seconds=delay), self._seq, timer)
        )
        return timer

    def advance(self, seconds: float) -> None:
        target = self._now + timedelta(seconds=seconds)
        while self._heap and self._heap[0][0] <= target:
            when, _seq, timer = heapq.heappop(self._heap)
            self._now = when
            if timer.cancelled:
                continue
            timer.callback()
            if timer.period is not None and not timer.cancelled:
                self._seq += 1
                heapq.heappush(
                    self._heap,
                    (when + timedelta(seconds=timer.period), self._seq, timer),
                )
        self._now = target


# -------------------------------------------------------------------- harness


class House:
    """A hub with one real simulated switch module, an API and a cloud."""

    def __init__(
        self,
        *,
        transport: Optional[Any] = None,
        store: Optional[Store] = None,
        worker: bool = False,
        **settings: Any,
    ) -> None:
        self.clock = FakeClock()
        self.store = store if store is not None else Store()

        self.device = APIServer(
            DeviceInfo("veyviz-sw-bed1", "switch4", "aa:bb:cc", "2025.5.0")
        )
        self.light = self.device.add("relay1", "Relay1", EntityKind.SWITCH, state=False)
        self.light.command_handler = lambda command: self.light.publish(
            bool(command.get("state"))
        )
        self.client = APIClient(self.device, clock=self.clock)
        self.client.connect()

        self.agent = VeyvizAgent(site="kochi", clock=self.clock, store=self.store)
        self.transport = transport if transport is not None else MemoryTransport()
        self.api: ApiModule = self.agent.register("api", ApiModule())
        self.cloud: CloudModule = self.agent.register(
            "cloud",
            CloudModule(transport=self.transport, worker=worker, **settings),
        )
        self.agent.attach(None, {"sw_bed1": self.client})

    def switch(self, state: bool) -> bool:
        """The control path: what a customer's thumb does."""
        response = self.api.control("sw_bed1.relay1", {"state": state})
        return bool(response.body.get("ok"))


@pytest.fixture()
def house() -> House:
    return House()


# ============================================== the named proof: nothing is lost


def test_the_cloud_goes_away_mid_batch_and_nothing_is_lost() -> None:
    """Take the internet away halfway through, keep switching lights, lose nothing.

    The shape of the test is the shape of a bad evening in Kerala: the hub is
    happily syncing, the ISP drops, the household carries on using the house for
    an hour, and then the line comes back. Afterwards, every durable record the
    house produced must be on the other side exactly once and in order, and not
    one light must have failed to switch while the link was down.
    """
    transport = MemoryTransport(fail_after=3)
    house = House(transport=transport, batch_size=1)

    # A quiet evening: three records go out normally.
    for index in range(3):
        house.cloud.queue("guardian.visit", {"caretaker": f"visit-{index}"})
    assert house.cloud.flush_all() == 3
    assert transport.ids() == [1, 2, 3]

    # The ISP drops, mid-operation. The next send is the one that fails.
    queued_ids = [1, 2, 3]
    for index in range(3, 9):
        envelope = house.cloud.queue("guardian.visit", {"caretaker": f"visit-{index}"})
        queued_ids.append(envelope.id)
    assert house.cloud.flush_all() == 0
    assert transport.accepting is False
    assert house.cloud.online is False
    assert house.cloud.pending == 6, "the undelivered records must still be queued"

    # An hour of the house being used, with no cloud at all. Control is local,
    # so none of this is affected -- that is the whole point of rule 1.
    for _ in range(20):
        assert house.switch(True) is True
        assert house.light.state is True
        assert house.switch(False) is True
        assert house.light.state is False

    # And the hub keeps producing records while offline. They queue too.
    for index in range(9, 12):
        queued_ids.append(
            house.cloud.queue("assurance.heartbeat", {"beat": index}).id
        )
    assert house.cloud.pending == 9

    # The line comes back.
    transport.bring_the_cloud_back()
    assert house.cloud.flush_all() == 9
    assert house.cloud.pending == 0
    assert house.cloud.online is True

    delivered = transport.ids()
    assert delivered == queued_ids, "delivered out of order, duplicated or lost"
    assert len(set(delivered)) == len(delivered), "a record was delivered twice"
    assert house.cloud.dropped == 0


def test_local_control_is_unaffected_while_the_cloud_hangs() -> None:
    """A transport parked mid-send cannot park the house.

    This is the failure that a "queues when offline" claim usually misses. A
    server that refuses a connection fails fast; a server that accepts it and
    then says nothing holds the socket open until a timeout, and any design that
    sends on the caller's thread is frozen for the duration. Here the worker is
    genuinely inside ``transport.send`` -- proven by ``entered.wait()`` -- while
    twenty commands go through the local API.
    """
    gate = threading.Event()
    transport = MemoryTransport(block=gate)
    house = House(transport=transport, worker=True)
    try:
        house.cloud.queue("guardian.visit", {"caretaker": "stuck"})
        assert transport.entered.wait(5.0), "the worker never reached the transport"

        # The cloud thread is now blocked inside send(). The house is not.
        for _ in range(20):
            assert house.switch(True) is True
            assert house.light.state is True
            assert house.switch(False) is True
        assert house.api.commands_served == 40

        # Queueing more while it hangs also does not block.
        for index in range(5):
            house.cloud.queue("assurance.heartbeat", {"beat": index})
        assert house.cloud.pending >= 5
    finally:
        gate.set()
        house.cloud.stop()

    # Everything queued during the hang is still there to be sent.
    assert house.cloud.pending + house.cloud.delivered == 6


def test_queue_never_touches_the_network() -> None:
    """``queue`` must not be able to reach the network, even in principle.

    Traced rather than asserted by reading, so a future edit that adds "just a
    quick health check" to the enqueue path fails here. A durable kind is
    included deliberately: that path *does* write to the local store, which is
    a flash write on the hub's own SD card and nothing a customer waits on --
    but it still must not open a socket.
    """
    house = House()
    entered: Set[str] = set()

    def _tracer(frame: Any, event: str, _arg: Any) -> Any:
        if event == "call":
            name = frame.f_globals.get("__name__")
            if isinstance(name, str):
                entered.add(name)
        return None

    previous = sys.gettrace()
    sys.settrace(_tracer)
    try:
        house.cloud.queue("telemetry.power", {"w": 412.0})
        house.cloud.queue("guardian.visit", {"caretaker": "Ramesh"})
    finally:
        sys.settrace(previous)

    forbidden = [
        name
        for name in entered
        if name.split(".")[0] in ("socket", "ssl", "http", "urllib")
    ]
    assert not forbidden, f"queue() entered {sorted(forbidden)}"
    assert house.transport.calls == 0


# ==================================================================== durability


def test_durable_records_survive_a_reboot_and_telemetry_does_not() -> None:
    """A caretaker's visit outlives a power cut. A power sample does not need to.

    Writing every telemetry sample to flash would kill the SD card the hub lives
    on, and the store already holds the reading locally at full resolution. A
    visit log is a promise; a wattage at 20:31 is a convenience.
    """
    store = Store()
    # ``agent.attach`` has already called ``start()``, which is what restores a
    # backlog on a real hub too.
    first = House(store=store)
    first.cloud.queue("guardian.visit", {"caretaker": "Ramesh"})
    first.cloud.queue("telemetry.power", {"w": 412.0})
    first.cloud.queue("assurance.heartbeat", {"beat": 1})
    assert first.cloud.pending == 3
    parked = store.get_config(QUEUE_CONFIG_KEY)
    assert [record["kind"] for record in parked] == [
        "guardian.visit",
        "assurance.heartbeat",
    ]

    # The power goes out. The hub comes back with the same store.
    second = House(store=store)
    restored = second.cloud.pending_envelopes()
    assert [envelope.kind for envelope in restored] == [
        "guardian.visit",
        "assurance.heartbeat",
    ]
    # Ids are not reused, so the receiver's idempotency key still works.
    fresh = second.cloud.queue("guardian.visit", {"caretaker": "Ramesh again"})
    assert fresh.id > max(envelope.id for envelope in restored)

    assert second.cloud.flush_all() == 3
    assert second.transport.ids() == [envelope.id for envelope in restored] + [fresh.id]


def test_an_unrecognised_kind_is_treated_as_durable() -> None:
    """Guessing wrong towards "keep it" costs flash. The other way loses a record."""
    assert _is_durable("guardian.visit") is True
    assert _is_durable("something.nobody.thought.of") is True
    assert _is_durable("telemetry.power") is False
    assert _is_durable("telemetry") is False
    assert _is_durable("telemetrytwo.power") is True


def test_a_full_queue_sheds_telemetry_and_never_an_alert() -> None:
    house = House(max_queue=5)
    house.cloud.queue("alert.leak", {"room": "utility"})
    for index in range(20):
        house.cloud.queue("telemetry.power", {"w": index})
    kinds = [envelope.kind for envelope in house.cloud.pending_envelopes()]
    assert house.cloud.pending == 5
    assert kinds.count("alert.leak") == 1
    assert house.cloud.dropped == 16
    # The telemetry that survived is the newest, because the oldest is the least
    # interesting sample to a dashboard catching up.
    surviving = [
        envelope.payload["w"]
        for envelope in house.cloud.pending_envelopes()
        if envelope.kind == "telemetry.power"
    ]
    assert surviving == [16, 17, 18, 19]


def test_a_queue_of_only_durable_records_grows_rather_than_forgetting() -> None:
    """Ten thousand undelivered alerts is a problem. Deleting them is not a fix."""
    house = House(max_queue=3)
    for index in range(10):
        house.cloud.queue("alert.leak", {"n": index})
    assert house.cloud.pending == 10
    assert house.cloud.dropped == 0


# ===================================================================== the sender


def test_a_failed_batch_goes_back_to_the_front_in_order(house: House) -> None:
    """Order is part of the contract: an alert must not arrive after its own fix."""
    for index in range(5):
        house.cloud.queue("alert.leak", {"n": index})
    house.transport.take_the_cloud_away()
    assert house.cloud.flush() == 0
    assert [envelope.payload["n"] for envelope in house.cloud.pending_envelopes()] == [
        0,
        1,
        2,
        3,
        4,
    ]
    house.transport.bring_the_cloud_back()
    assert house.cloud.flush_all() == 5
    assert [envelope.payload["n"] for envelope in house.transport.delivered] == [
        0,
        1,
        2,
        3,
        4,
    ]


def test_records_queued_during_a_send_are_not_dropped_with_the_batch() -> None:
    """A record produced while a batch is in flight has not been delivered.

    The batch is removed from the front by identity, not by count, precisely so
    that an alert raised during the send is not silently consumed by the
    acknowledgement of the batch before it.
    """
    house = House(batch_size=2)
    house.cloud.queue("alert.leak", {"n": 0})
    house.cloud.queue("alert.leak", {"n": 1})

    original = house.transport.send

    def _send_and_interrupt(batch: Any) -> bool:
        house.cloud.queue("alert.smoke", {"n": 2})
        return original(batch)

    house.transport.send = _send_and_interrupt  # type: ignore[assignment]
    assert house.cloud.flush() == 2
    remaining = house.cloud.pending_envelopes()
    assert [envelope.kind for envelope in remaining] == ["alert.smoke"]


def test_backoff_grows_and_resets(house: House) -> None:
    """A house whose broadband died at breakfast must not retry all day.

    Counted in clock pokes rather than seconds slept, so the module never blocks
    on a duration and a virtual clock drives the whole thing.
    """
    house.cloud.queue("alert.leak", {"n": 0})
    house.transport.take_the_cloud_away()
    ticks: List[int] = []
    for _ in range(len(DEFAULT_BACKOFF_S) + 2):
        house.cloud.flush()
        ticks.append(house.cloud._skip_ticks)
    assert ticks == sorted(ticks), "backoff must not shrink while it keeps failing"
    assert ticks[-1] == int(DEFAULT_BACKOFF_S[-1] / house.cloud.flush_interval_s)

    house.transport.bring_the_cloud_back()
    assert house.cloud.flush() == 1
    assert house.cloud._skip_ticks == 0
    assert house.cloud.last_error is None


def test_the_clock_drives_the_sender_and_the_backoff() -> None:
    # A five-second poll so the first backoff step is longer than one poke and
    # therefore actually skips one; at the thirty-second default it would not,
    # which is correct behaviour and a bad demonstration of it.
    house = House(flush_interval_s=5.0)
    house.cloud.queue("alert.leak", {"n": 0})
    house.clock.advance(house.cloud.flush_interval_s)
    assert house.cloud.delivered == 1

    house.transport.take_the_cloud_away()
    house.cloud.queue("alert.leak", {"n": 1})
    house.clock.advance(house.cloud.flush_interval_s)
    assert house.cloud.pending == 1
    skipping = house.cloud._skip_ticks
    assert skipping > 0
    # The next few pokes are skipped rather than retried.
    house.clock.advance(house.cloud.flush_interval_s)
    assert house.cloud._skip_ticks == skipping - 1
    house.cloud.stop()


def test_with_no_transport_nothing_is_pretended_to_be_delivered() -> None:
    house = House(transport=None)
    house.cloud.transport = None
    house.cloud.queue("alert.leak", {"n": 0})
    assert house.cloud.flush() == 0
    assert house.cloud.pending == 1
    assert house.cloud.snapshot()["configured"] is False


def test_a_transport_that_returns_false_is_a_failure_not_a_delivery(
    house: House,
) -> None:
    house.cloud.queue("alert.leak", {"n": 0})
    house.transport.send = lambda batch: False  # type: ignore[assignment]
    assert house.cloud.flush() == 0
    assert house.cloud.pending == 1
    assert house.cloud.last_error == "transport declined the batch"


def test_stop_does_not_drain(house: House) -> None:
    """Teardown must not block on the network that is probably the reason for it."""
    house.transport.take_the_cloud_away()
    house.cloud.queue("alert.leak", {"n": 0})
    house.cloud.stop()
    assert house.cloud.pending == 1
    assert house.transport.delivered == []


# ============================================================== integration


def test_cloud_is_the_outbound_queue_other_modules_find(house: House) -> None:
    """``guardian`` and ``assurance`` look for a module with a callable ``queue``.

    They deliberately do not import this module -- the arrow points outward
    only. This asserts the duck type they rely on has not drifted.
    """
    found = [
        module
        for module in house.agent.modules.values()
        if callable(getattr(module, "queue", None))
    ]
    assert found == [house.cloud]
    house.cloud.queue("guardian.condition_record", {"month": "2025-06"})
    assert house.cloud.pending == 1


def test_cloud_works_as_a_notify_pusher(house: House) -> None:
    class _Notification:
        message = "on course to cross 250 units"

        def as_dict(self) -> Dict[str, Any]:
            return {"type": "slab_crossing", "message": self.message, "rupees": 297.0}

    assert house.cloud.send(_Notification()) is True
    envelope = house.cloud.pending_envelopes()[0]
    assert envelope.kind == "notify.push"
    assert envelope.payload["rupees"] == 297.0


def test_envelopes_round_trip_through_json(house: House) -> None:
    original = house.cloud.queue("guardian.visit", {"who": "Ramesh", "minutes": 24})
    restored = Envelope.from_dict(original.as_dict())
    assert restored.id == original.id
    assert restored.kind == original.kind
    assert restored.payload == original.payload
    assert restored.at == original.at
    assert restored.durable is True


def test_snapshot_says_what_the_link_is_doing(house: House) -> None:
    house.cloud.queue("alert.leak", {"n": 0})
    house.cloud.queue("telemetry.power", {"w": 1.0})
    snapshot = house.cloud.snapshot()
    assert snapshot["pending"] == 2
    assert snapshot["pending_durable"] == 1
    assert snapshot["configured"] is True
    assert snapshot["online"] is False
    house.cloud.flush_all()
    assert house.cloud.snapshot()["online"] is True


# ================================================================== the boundary


def test_cloud_cannot_actuate() -> None:
    """Rule 1 from the other side: nothing here can switch anything.

    The AST is inspected rather than the behaviour, because "we never call it"
    is a property of every line in the file and not of the ones a test happens
    to execute.
    """
    with open(cloud_module.__file__, encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in (
                "command",
                "send_command",
                "switch_command",
                "execute_service",
            ), f"cloud.py references .{node.attr} on line {node.lineno}"
    # And there is no inbound path at all: no method takes an instruction from
    # outside the house.
    assert not hasattr(CloudModule, "receive")
    assert not hasattr(CloudModule, "poll")
    assert not hasattr(CloudModule, "on_message")


def test_cloud_does_not_import_sim_or_the_agent() -> None:
    with open(cloud_module.__file__, encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    for node in ast.walk(tree):
        names: List[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        for name in names:
            head = name.split(".")[0]
            assert head != "sim", "the hub must never import the simulator"
            assert name != "veyviz_agent.agent", (
                "cloud must not import the agent: it is handed one, and an "
                "import edge here is the beginning of an inbound path"
            )


def test_cloud_has_no_on_state_hook() -> None:
    """A state push is the reply half of a control operation.

    An ``on_state`` here would put a cloud frame inside the path a customer's
    thumb waits on -- which is exactly what ``test_no_control_path_touches_cloud``
    traces for. The absence is load-bearing, so it is asserted.
    """
    assert not hasattr(CloudModule, "on_state")


def test_cloud_reads_no_wall_clock() -> None:
    with open(cloud_module.__file__, encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    banned = {("datetime", "now"), ("datetime", "utcnow"), ("time", "sleep")}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            value = node.func.value
            if isinstance(value, ast.Name):
                assert (value.id, node.func.attr) not in banned


def test_the_https_transport_opens_nothing_until_it_sends() -> None:
    """Constructing the production transport must not touch the network.

    A hub with a cloud subscription it cannot currently reach is an ordinary
    Tuesday, and a constructor that dialled out would make ``CloudModule``
    construction -- which happens during boot -- depend on the ISP.
    """
    transport = HttpsTransport("cloud.example", token="t", timeout_s=0.5)
    assert transport.context.check_hostname is True
    assert transport.context.verify_mode is ssl.CERT_REQUIRED

    # A refused connection is a TransportError, not an OSError escaping into
    # the worker. Bound and closed so the port is guaranteed refused rather
    # than merely probably unused, and it is loopback: no test reaches the
    # internet.
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()

    unreachable = HttpsTransport("127.0.0.1", port=port, timeout_s=0.5)
    with pytest.raises(TransportError):
        unreachable.send([Envelope(id=1, kind="alert.leak", payload={})])


def test_transport_errors_are_caught_not_propagated(house: House) -> None:
    """A transport that raises anything at all is a failed send, never a crash."""

    for exception in (TransportError("no route"), OSError("EHOSTUNREACH"), ValueError()):

        def _raise(_batch: Any, exc: BaseException = exception) -> bool:
            raise exc

        house.cloud.queue("alert.leak", {"n": 0})
        house.transport.send = _raise  # type: ignore[assignment]
        assert house.cloud.flush() == 0
        assert house.cloud.online is False
    assert house.cloud.pending == 3
