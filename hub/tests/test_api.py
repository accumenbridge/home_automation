"""Tests for :mod:`veyviz_agent.api`.

The contract names one test here, ``test_no_control_path_touches_cloud``, and it
is not a unit test. It is a structural proof in five parts, because the claim it
defends -- *a light switches over the LAN and nothing else* -- is the kind that
stays true right up until somebody adds one convenient import:

1. **The import graph.** Every ``veyviz_agent`` module reachable from ``api``,
   walked with :mod:`ast`, must not include ``cloud``.
2. **A fresh import with ``veyviz_agent.cloud`` banned from the import system.**
   A lazy ``import`` inside a function would survive part 1 and dies here.
3. **An execution trace.** ``sys.settrace`` records every Python frame entered
   while a bedroom light is switched, and not one of them may belong to the
   cloud module or to any networking library.
4. **No socket, no DNS.** ``socket.connect``, ``socket.create_connection``,
   ``socket.getaddrinfo`` and ``SSLContext.wrap_socket`` are all made to raise
   for the duration of the same operation.
5. **The registered cloud module is untouched.** A real ``CloudModule`` is
   registered on the agent with its ``queue`` instrumented, and it must not be
   called once.

The other tests here are about the things that go wrong in a house rather than
in a diagram: a disconnected device must refuse a command rather than queue it,
an unavailable reading must reach the app as unknown rather than as zero, and a
provisioning endpoint must never hand back the encryption key it was given.

Nothing here reads wall time. Two tests bind a real socket, both to 127.0.0.1.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import heapq
import http.client
import importlib
import json
import os
import socket
import ssl
import sys
import threading
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import pytest

from sim.esphome_api import UNAVAILABLE, APIClient, APIServer, DeviceInfo, EntityKind
from veyviz_agent import api as api_module
from veyviz_agent.agent import VeyvizAgent
from veyviz_agent.api import (
    API_ROOT,
    OP_TEXT,
    WS_GUID,
    ApiModule,
    BindRefused,
    LocalServer,
    MemorySession,
    accept_key,
    decode_frame,
    encode_frame,
    encode_state,
    is_local_address,
    jsonable,
    require_local_bind,
)
from veyviz_agent.clock import IST
from veyviz_agent.cloud import CloudModule, MemoryTransport
from veyviz_agent.store import Store

START = datetime(2025, 6, 10, 20, 30, 0, tzinfo=IST)

#: A token long enough that :meth:`ApiModule._post_provision` accepts it.
TOKEN = "veyviz-site-token-0123456789"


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
    """A hub with two real simulated devices on the other end of the API.

    The real ``APIServer``/``APIClient`` rather than a mock, so UNAVAILABLE
    behaves the way it will on site: a device that drops off the network reads
    unknown, not "off".
    """

    def __init__(self, *, token: Optional[str] = None, cloud: bool = False) -> None:
        self.clock = FakeClock()
        self.store = Store()

        self.sw_bed1 = APIServer(
            DeviceInfo("veyviz-sw-bed1", "switch4", "aa:bb:cc", "2025.5.0")
        )
        self.light = self._relay(self.sw_bed1, "relay1", "Relay1")
        self.fan = self._relay(self.sw_bed1, "relay2", "Relay2")
        self.sw_bed1.add(
            "veyviz_version", "Veyviz Version", EntityKind.TEXT_SENSOR, state="0.1.0"
        )

        self.sw_living = APIServer(
            DeviceInfo("veyviz-sw-living", "switch4", "dd:ee:ff", "2025.5.0")
        )
        self.socket_living = self._relay(self.sw_living, "relay3", "Relay3")
        self.pooja = self._relay(self.sw_living, "relay4", "Relay4")

        self.clients = {
            "sw_bed1": APIClient(self.sw_bed1, clock=self.clock),
            "sw_living": APIClient(self.sw_living, clock=self.clock),
        }
        for client in self.clients.values():
            client.connect()

        self.agent = VeyvizAgent(site="kochi", clock=self.clock, store=self.store)
        self.api: ApiModule = self.agent.register("api", ApiModule(token=token))
        self.cloud: Optional[CloudModule] = None
        if cloud:
            self.transport = MemoryTransport()
            self.cloud = self.agent.register(
                "cloud", CloudModule(transport=self.transport, worker=False)
            )
        self.agent.attach(None, self.clients)

    @staticmethod
    def _relay(server: APIServer, object_id: str, name: str) -> Any:
        entity = server.add(object_id, name, EntityKind.SWITCH, state=False)
        entity.command_handler = lambda command, e=entity: e.publish(
            bool(command.get("state"))
        )
        return entity

    def session(self, *, subscribe: bool = False) -> MemorySession:
        session = MemorySession()
        self.api.attach_session(session)
        if subscribe:
            self.api.message(session, json.dumps({"op": "subscribe"}))
            session.sent.clear()
        return session

    def switch(self, key: str, state: bool, session: Optional[MemorySession] = None) -> Dict[str, Any]:
        """Do the thing a customer's thumb does, over the WebSocket protocol."""
        target = session or self.session()
        reply = self.api.message(
            target, json.dumps({"id": 1, "op": "command", "key": key, "state": state})
        )
        assert reply is not None
        return json.loads(reply)


@pytest.fixture()
def house() -> House:
    return House()


# ===================================================================== the rule


def _veyviz_imports(module_name: str) -> Set[str]:
    """Every ``veyviz_agent`` module ``module_name`` imports, transitively.

    Read out of the source with :mod:`ast` rather than from ``sys.modules``,
    because ``sys.modules`` reflects whatever the whole test session happens to
    have imported and would call every module a dependency of every other.
    """
    seen: Set[str] = set()
    queue = [module_name]
    while queue:
        name = queue.pop()
        if name in seen:
            continue
        seen.add(name)
        module = importlib.import_module(f"veyviz_agent.{name}")
        with open(module.__file__, encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        for node in ast.walk(tree):
            targets: List[str] = []
            if isinstance(node, ast.Import):
                targets = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    targets = [node.module]
                    targets += [f"{node.module}.{a.name}" for a in node.names]
            for target in targets:
                if target.startswith("veyviz_agent."):
                    tail = target.split(".", 1)[1].split(".")[0]
                    if tail not in seen:
                        queue.append(tail)
    return seen


class _BlockImport:
    """A meta-path finder that refuses to let one module be imported."""

    def __init__(self, banned: str) -> None:
        self.banned = banned
        self.attempts = 0

    def find_module(self, fullname: str, path: Any = None) -> Any:  # pragma: no cover
        return self.find_spec(fullname, path)

    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> Any:
        if fullname == self.banned:
            self.attempts += 1
            raise ImportError(
                f"{fullname} is banned for this test: the control path must not "
                "need it, at import time or lazily"
            )
        return None


def test_no_control_path_touches_cloud() -> None:
    """Switching a light involves the LAN and nothing else. Five proofs.

    A 900 ms cloud round trip to switch a bedroom light sends people back to the
    wall switch, and once they go back they do not come back. So this is not a
    latency budget to be tuned later -- the cloud is structurally not on the
    path, and each part below closes one way it could creep back on.
    """
    # ---- 1. the import graph, read from source ---------------------------
    reachable = _veyviz_imports("api")
    assert "cloud" not in reachable, (
        f"veyviz_agent.api reaches veyviz_agent.cloud through {sorted(reachable)}; "
        "the local control path must not depend on the cloud in any way"
    )

    # ---- 2. re-import api with veyviz_agent.cloud banned outright --------
    blocker = _BlockImport("veyviz_agent.cloud")
    saved_api = sys.modules.get("veyviz_agent.api")
    saved_cloud = sys.modules.pop("veyviz_agent.cloud", None)
    sys.modules.pop("veyviz_agent.api", None)
    sys.meta_path.insert(0, blocker)
    try:
        fresh = importlib.import_module("veyviz_agent.api")
        assert fresh.API_ROOT == API_ROOT
        assert blocker.attempts == 0, "importing api tried to import cloud"
    finally:
        sys.meta_path.remove(blocker)
        # Put the originals back so the rest of the session keeps one identity
        # for the module -- a second copy would make isinstance checks lie.
        if saved_api is not None:
            sys.modules["veyviz_agent.api"] = saved_api
        if saved_cloud is not None:
            sys.modules["veyviz_agent.cloud"] = saved_cloud

    # ---- the operation under test ---------------------------------------
    house = House(cloud=True)
    assert house.cloud is not None
    cloud_calls: List[Any] = []
    real_queue = house.cloud.queue
    house.cloud.queue = lambda kind, payload: (  # type: ignore[assignment]
        cloud_calls.append(kind),
        real_queue(kind, payload),
    )[1]
    session = house.session()
    message = json.dumps({"id": 4, "op": "command", "key": "sw_bed1.relay1", "state": True})

    # ---- 4. no socket, no TLS, no DNS, for the whole operation ------------
    def _forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the control path opened a network connection")

    patched = [
        (socket.socket, "connect", socket.socket.connect),
        (socket, "create_connection", socket.create_connection),
        (socket, "getaddrinfo", socket.getaddrinfo),
        (ssl.SSLContext, "wrap_socket", ssl.SSLContext.wrap_socket),
    ]
    for owner, name, _original in patched:
        setattr(owner, name, _forbidden)

    # ---- 3. trace every Python frame the operation enters -----------------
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
        reply = house.api.message(session, message)
    finally:
        sys.settrace(previous)
        for owner, name, original in patched:
            setattr(owner, name, original)

    assert reply is not None and json.loads(reply)["ok"] is True
    assert house.light.state is True, "the light did not actually switch"

    forbidden_prefixes = (
        "veyviz_agent.cloud",
        "socket",
        "ssl",
        "http.client",
        "urllib",
        "requests",
        "httpx",
    )
    offenders = sorted(
        name
        for name in entered
        if any(name == p or name.startswith(p + ".") for p in forbidden_prefixes)
    )
    assert not offenders, f"the control path entered {offenders}"

    # ---- 5. the registered cloud module was never asked for anything ------
    assert cloud_calls == [], f"the control path handed {cloud_calls} to the cloud"
    assert house.cloud.pending == 0
    assert house.transport.calls == 0


def test_the_control_path_works_with_the_cloud_module_broken() -> None:
    """A cloud that raises on every call cannot stop a light switching.

    Part 5 above proves the cloud is not *called*. This proves the stronger
    thing: even a cloud module that would explode if it were called changes
    nothing, because control never reaches it.
    """
    house = House(cloud=True)

    def _explode(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("the cloud is on fire")

    assert house.cloud is not None
    house.cloud.queue = _explode  # type: ignore[assignment]
    house.cloud.flush = _explode  # type: ignore[assignment]
    house.transport.send = _explode  # type: ignore[assignment]

    assert house.switch("sw_bed1.relay1", True)["ok"] is True
    assert house.light.state is True
    assert house.switch("sw_bed1.relay1", False)["ok"] is True
    assert house.light.state is False


# =============================================================== the control path


def test_websocket_command_switches_the_light(house: House) -> None:
    reply = house.switch("sw_bed1.relay1", True)
    assert reply == {
        "id": 1,
        "ok": True,
        "op": "command",
        "key": "sw_bed1.relay1",
        "value": True,
        "available": True,
    }
    assert house.light.state is True


def test_a_human_tap_on_a_socket_is_not_refused(house: House) -> None:
    """``rules.py`` refuses to *automate* a socket. A person is not an automation.

    The socket rule exists because an immersion rod can be plugged into one and
    an automation cannot know that. A customer holding their phone has decided,
    and a product that argues with a deliberate tap is one people work around --
    usually by leaving the socket switched on permanently, which is worse.
    """
    assert house.switch("sw_living.relay3", True)["ok"] is True
    assert house.socket_living.state is True
    assert house.switch("sw_living.relay4", True)["ok"] is True
    assert house.pooja.state is True


def test_a_command_to_a_disconnected_device_is_refused_not_queued(
    house: House,
) -> None:
    """503 now beats a light that switches itself on when the WiFi returns.

    The agent already drops commands to a disconnected device; the API's job is
    to say so, because an app that gets silence retries, and a retry on a
    control channel switches something twice.
    """
    house.sw_bed1.drop_all("wifi down")
    reply = house.switch("sw_bed1.relay1", True)
    assert reply["ok"] is False
    assert reply["error"] == "sw_bed1 is not connected"
    assert house.light.state is False

    # And nothing was stashed for later.
    house.clients["sw_bed1"].connect()
    assert house.light.state is False


def test_unknown_keys_are_404_not_500(house: House) -> None:
    assert house.switch("sw_bed1.nonexistent", True)["error"].startswith("no entity")
    assert house.switch("not_a_device.relay1", True)["error"].startswith("no entity")
    bad = house.api.control("no-dot-here", {"state": True})
    assert bad.status == 400


def test_an_unavailable_reading_reaches_the_app_as_unknown(house: House) -> None:
    """Rule 5 on the wire: a dropped device is unknown, not off.

    ``{"value": null}`` alone would let a careless client render a dark icon,
    which is a wrong number wearing a light bulb. The explicit ``available``
    flag makes the distinction impossible to miss.
    """
    assert encode_state(True) == {"value": True, "available": True}
    assert encode_state(UNAVAILABLE) == {"value": None, "available": False}

    house.sw_bed1.drop_all("wifi down")
    response = house.api.rest("GET", "/state/sw_bed1.relay1")
    assert response.status == 200
    assert response.body["available"] is False
    assert response.body["value"] is None


def test_state_pushes_reach_subscribed_apps_and_only_those(house: House) -> None:
    watcher = house.session(subscribe=True)
    quiet = house.session()

    house.light.publish(True)
    messages = watcher.drain()
    assert {"op": "state", "key": "sw_bed1.relay1", "value": True, "available": True} in messages
    assert quiet.sent == []

    house.api.message(watcher, json.dumps({"op": "unsubscribe"}))
    watcher.drain()
    house.light.publish(False)
    assert watcher.sent == []


def test_a_dead_session_is_dropped_rather_than_retried(house: House) -> None:
    watcher = house.session(subscribe=True)
    watcher.close()
    house.light.publish(True)
    assert house.api.subscribers() == []
    assert house.api.sessions() == []


def test_the_api_can_be_the_notify_pusher(house: House) -> None:
    """Local-first notification: the phone on the house WiFi, no internet."""
    watcher = house.session(subscribe=True)
    delivered = house.api.send(
        {"type": "leak", "message": "water on the utility floor", "tier": "safety"}
    )
    assert delivered is True
    assert watcher.drain() == [
        {
            "op": "notification",
            "type": "leak",
            "message": "water on the utility floor",
            "tier": "safety",
        }
    ]


def test_the_app_can_read_state_and_take_a_snapshot(house: House) -> None:
    session = house.session()
    house.light.publish(True)

    hello = json.loads(house.api.message(session, json.dumps({"op": "hello"})) or "{}")
    assert hello == {"ok": True, "op": "hello", "site": "kochi"}

    pong = json.loads(house.api.message(session, json.dumps({"op": "ping"})) or "{}")
    assert pong == {"ok": True, "op": "pong"}

    one = json.loads(
        house.api.message(session, json.dumps({"op": "state", "key": "sw_bed1.relay1"}))
        or "{}"
    )
    assert one == {
        "ok": True,
        "op": "state",
        "key": "sw_bed1.relay1",
        "value": True,
        "available": True,
    }

    snapshot = json.loads(house.api.message(session, json.dumps({"op": "snapshot"})) or "{}")
    assert snapshot["states"]["sw_bed1.relay1"] == {"value": True, "available": True}
    assert set(snapshot["states"]) == set(house.agent.entities)


def test_an_oversized_body_is_refused_unread(house: House) -> None:
    """A provisioning payload is a few hundred bytes. This is a bug or an attack."""
    server = LocalServer(house.api, host="127.0.0.1", port=0).start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        connection.putrequest("POST", f"{API_ROOT}/command")
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", str(80 * 1024 * 1024))
        connection.endheaders()
        assert connection.getresponse().status == 413
        connection.close()
    finally:
        server.stop()


def test_unknown_ops_are_answered_not_dropped(house: House) -> None:
    reply = house.api.message(house.session(), json.dumps({"id": 2, "op": "wat"}))
    assert reply is not None
    assert json.loads(reply) == {"id": 2, "ok": False, "error": "unknown op 'wat'"}
    assert json.loads(house.api.message(house.session(), "not json") or "{}")["ok"] is False


# ==================================================================== REST


def test_health_reports_degraded_rather_than_down(house: House) -> None:
    healthy = house.api.rest("GET", f"{API_ROOT}/health")
    assert healthy.body["status"] == "ok"
    assert healthy.body["devices_connected"] == 2

    house.sw_bed1.drop_all("wifi down")
    degraded = house.api.rest("GET", "/health")
    assert degraded.body["status"] == "degraded"
    assert degraded.body["devices_connected"] == 1


def test_diagnostics_collects_module_snapshots_duck_typed(house: House) -> None:
    """The API must not import every module in the hub to render a page."""

    class Chatty:
        def snapshot(self) -> Dict[str, Any]:
            return {"rooms": 3}

    class Silent:
        pass

    class Broken:
        def snapshot(self) -> Dict[str, Any]:
            raise RuntimeError("nope")

    house.agent.register("presence", Chatty())
    house.agent.register("rules", Silent())
    house.agent.register("vitals", Broken())
    body = house.api.rest("GET", "/diagnostics").body
    assert body["modules"]["presence"] == {"rooms": 3}
    assert body["modules"]["rules"] == {"snapshot": None}
    assert body["modules"]["vitals"]["error"].startswith("RuntimeError")
    assert body["store_rows"]["events"] == 0
    assert body["entities"] == len(house.agent.entities)


def test_rest_command_is_the_same_control_path(house: House) -> None:
    response = house.api.rest("POST", "/command", {"key": "sw_bed1.relay2", "state": True})
    assert response.status == 200
    assert house.fan.state is True


def test_unknown_routes_are_404(house: House) -> None:
    assert house.api.rest("GET", "/nope").status == 404
    assert house.api.rest("GET", "/wrong/prefix/health").status == 404
    assert house.api.rest("POST", "/health").status == 404


# ============================================================== provisioning


def test_provisioning_never_hands_back_an_encryption_key() -> None:
    """A provisioning API that echoes its input hands the keys to whoever asks second."""
    house = House()
    added = house.api.rest(
        "POST",
        "/provision/devices",
        {
            "name": "sw_bed1",
            "host": "192.168.1.51",
            "device_type": "switch4",
            "encryption_key": "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=",
        },
    )
    assert added.status == 200
    assert "encryption_key" not in added.body["device"]
    assert added.body["device"]["encryption_key_set"] is True

    listed = house.api.rest("GET", "/provision/devices").body["devices"]
    assert "encryption_key" not in listed["sw_bed1"]
    # It was stored, though -- the hub needs it to connect.
    assert house.store.get_config("api.device_secrets")["sw_bed1"].startswith("AAEC")

    removed = house.api.rest("DELETE", "/provision/devices/sw_bed1")
    assert removed.status == 200
    assert house.api.rest("GET", "/provision/devices").body["devices"] == {}
    assert house.store.get_config("api.device_secrets") == {}


def test_the_first_run_window_closes_once_the_site_is_provisioned() -> None:
    """An installer can set the hub up before there is a secret. Once. From the hub."""
    house = House()
    status = house.api.rest("GET", "/provision/status").body
    assert status["first_run_window_open"] is True

    # From anywhere else on the LAN, even in the window: no.
    refused = house.api.rest(
        "POST", "/provision/site", {"name": "Kochi"}, remote="192.168.1.44"
    )
    assert refused.status == 401

    assert house.api.rest("POST", "/provision/site", {"name": "Kochi"}).status == 200
    assert house.api.rest("GET", "/provision/status").body["first_run_window_open"] is False

    # And now the window is shut, from the hub itself as well.
    shut = house.api.rest("POST", "/provision/site", {"name": "Elsewhere"})
    assert shut.status == 401
    assert "no site token" in shut.body["hint"]


def test_a_token_is_required_for_everything_once_it_is_set() -> None:
    house = House(token=TOKEN)
    assert house.api.rest("GET", "/health").status == 401
    assert house.api.rest("GET", "/health", token="wrong").status == 401
    assert house.api.rest("GET", "/health", token=TOKEN).status == 200
    assert (
        house.api.rest(
            "POST", "/command", {"key": "sw_bed1.relay1", "state": True}, token=TOKEN
        ).status
        == 200
    )
    assert house.light.state is True


def test_a_websocket_command_without_the_token_is_refused() -> None:
    house = House(token=TOKEN)
    session = MemorySession()
    reply = json.loads(
        house.api.message(session, json.dumps({"op": "command", "key": "sw_bed1.relay1", "state": True}))
        or "{}"
    )
    assert reply["ok"] is False and reply["error"] == "unauthorised"
    assert house.light.state is False

    ok = json.loads(
        house.api.message(
            session,
            json.dumps(
                {"op": "command", "key": "sw_bed1.relay1", "state": True, "token": TOKEN}
            ),
        )
        or "{}"
    )
    assert ok["ok"] is True
    assert house.light.state is True


def test_a_short_token_is_refused() -> None:
    house = House()
    assert house.api.rest("POST", "/provision/token", {"token": "abc"}).status == 400
    assert house.api.rest("POST", "/provision/token", {"token": TOKEN}).status == 200
    assert house.api.token == TOKEN
    assert house.store.get_config("api.token") == TOKEN


# ================================================================= addresses


def test_the_api_refuses_to_bind_where_the_internet_can_reach_it() -> None:
    assert require_local_bind("127.0.0.1") == "127.0.0.1"
    assert require_local_bind("192.168.1.10") == "192.168.1.10"
    assert require_local_bind("0.0.0.0", allow_any_interface=True) == "0.0.0.0"
    for public in ("8.8.8.8", "13.107.42.14", "0.0.0.0", "example.com"):
        with pytest.raises(BindRefused):
            require_local_bind(public)
    assert is_local_address("10.0.0.1") is True
    assert is_local_address("169.254.1.1") is True
    assert is_local_address("1.1.1.1") is False
    assert is_local_address("") is False


# ============================================================= frame codec


def _mask(payload: bytes, opcode: int = OP_TEXT) -> bytes:
    """A client frame: masked, as RFC 6455 requires of a client."""
    key = b"\x37\xfa\x21\x3d"
    masked = bytes(byte ^ key[index % 4] for index, byte in enumerate(payload))
    header = bytearray([0x80 | opcode])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header += length.to_bytes(2, "big")
    else:
        header.append(0x80 | 127)
        header += length.to_bytes(8, "big")
    return bytes(header) + key + masked


def test_websocket_frames_round_trip() -> None:
    # The magic GUID is pinned by value: a typo in it produces a handshake every
    # real client rejects, and nothing else in the hub would notice.
    assert WS_GUID == "258EAFA5-E914-47DA-95CA-5AB0DC85B11F"
    assert accept_key("dGhlIHNhbXBsZSBub25jZQ==") == base64.b64encode(
        hashlib.sha1(b"dGhlIHNhbXBsZSBub25jZQ==" + WS_GUID.encode("ascii")).digest()
    ).decode("ascii")
    # Whitespace around the header value must not change the answer.
    assert accept_key(" dGhlIHNhbXBsZSBub25jZQ== ") == accept_key(
        "dGhlIHNhbXBsZSBub25jZQ=="
    )

    for payload in (b"", b"hi", b"x" * 200, b"y" * 70000):
        frame, rest = decode_frame(_mask(payload))
        assert frame is not None and frame.payload == payload and rest == b""

    # A partial frame is not an error; it is "read more".
    whole = _mask(b"hello there")
    frame, rest = decode_frame(whole[:5])
    assert frame is None and rest == whole[:5]

    # Two frames in one read.
    frame, rest = decode_frame(_mask(b"one") + _mask(b"two"))
    assert frame is not None and frame.text == "one"
    frame, rest = decode_frame(rest)
    assert frame is not None and frame.text == "two"

    # An unmasked client frame is a protocol error, not something to guess at.
    with pytest.raises(ValueError):
        decode_frame(encode_frame(b"server frame"))


def test_jsonable_refuses_to_invent_a_number() -> None:
    assert jsonable(UNAVAILABLE) is None
    assert jsonable(float("nan")) is None
    assert jsonable(float("inf")) is None
    assert jsonable({"a": [1, True, "x"]}) == {"a": [1, True, "x"]}
    assert jsonable(datetime(2025, 6, 1, tzinfo=IST)) == "2025-06-01T00:00:00+05:30"


# ============================================================ over a real socket


class _WsClient:
    """A minimal RFC 6455 client, so the loopback test exercises real frames."""

    def __init__(self, host: str, port: int) -> None:
        self.sock = socket.create_connection((host, port), timeout=5.0)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {API_ROOT}/ws HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(request.encode("ascii"))
        header = b""
        while b"\r\n\r\n" not in header:
            chunk = self.sock.recv(1024)
            assert chunk, "server closed during the handshake"
            header += chunk
        assert b"101" in header.split(b"\r\n", 1)[0]
        assert accept_key(key).encode("ascii") in header
        self.buffer = header.split(b"\r\n\r\n", 1)[1]

    def send(self, payload: Dict[str, Any]) -> None:
        self.sock.sendall(_mask(json.dumps(payload).encode("utf-8")))

    def send_raw(self, payload: bytes, opcode: int) -> None:
        self.sock.sendall(_mask(payload, opcode))

    def receive_frame(self) -> Any:
        while True:
            frame, self.buffer = decode_frame(self.buffer, expect_mask=False)
            if frame is not None:
                return frame
            chunk = self.sock.recv(4096)
            assert chunk, "server closed while we were waiting"
            self.buffer += chunk

    def receive(self) -> Dict[str, Any]:
        return json.loads(self.receive_frame().text)

    def close(self) -> None:
        self.sock.close()


def test_a_real_app_switches_a_real_light_over_a_real_socket(house: House) -> None:
    """End to end on loopback: HTTP, the upgrade, a frame, a relay.

    Everything above tests the protocol without a file descriptor, which is what
    keeps it fast. This one proves the thin transport actually speaks HTTP and
    RFC 6455 to something that is not itself.
    """
    server = LocalServer(house.api, host="127.0.0.1", port=0).start()
    try:
        assert is_local_address(server.host)

        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        connection.request("GET", f"{API_ROOT}/health")
        response = connection.getresponse()
        assert response.status == 200
        assert json.loads(response.read())["site"] == "kochi"
        connection.close()

        client = _WsClient("127.0.0.1", server.port)
        try:
            client.send({"id": 1, "op": "subscribe"})
            assert client.receive()["ok"] is True
            client.send({"id": 2, "op": "command", "key": "sw_bed1.relay1", "state": True})
            # The state push and the command reply may arrive in either order.
            seen = [client.receive(), client.receive()]
            assert any(m.get("op") == "state" and m["value"] is True for m in seen)
            assert any(m.get("id") == 2 and m["ok"] is True for m in seen)
            assert house.light.state is True
        finally:
            client.close()
    finally:
        server.stop()


def test_a_malformed_request_does_not_take_the_server_down(house: House) -> None:
    server = LocalServer(house.api, host="127.0.0.1", port=0).start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        connection.request(
            "POST",
            f"{API_ROOT}/command",
            body=b"{not json",
            headers={"Content-Type": "application/json"},
        )
        assert connection.getresponse().status == 400
        connection.close()

        # Still serving.
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        connection.request("GET", f"{API_ROOT}/health")
        assert connection.getresponse().status == 200
        connection.close()
    finally:
        server.stop()


def test_the_transport_speaks_the_whole_protocol() -> None:
    """PUT, DELETE, both token headers, and the WebSocket control frames.

    The router is exercised without a socket everywhere else, so this is the one
    place the thin transport's own branches are checked against a real client:
    a browser or a phone that sends a ping and gets nothing back closes the
    connection, and an app that reconnects every thirty seconds is an app that
    misses state pushes.
    """
    house = House(token=TOKEN)
    server = LocalServer(house.api, host="127.0.0.1", port=0).start()
    try:
        def call(method: str, path: str, body: Any = None, **headers: str) -> Any:
            connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
            payload = json.dumps(body).encode("utf-8") if body is not None else None
            head = {"Content-Type": "application/json", **headers}
            connection.request(method, f"{API_ROOT}{path}", body=payload, headers=head)
            response = connection.getresponse()
            out = (response.status, json.loads(response.read() or b"{}"))
            connection.close()
            return out

        bearer = {"Authorization": f"Bearer {TOKEN}"}
        status, body = call("PUT", "/provision/site", {"name": "Kochi"}, **bearer)
        assert status == 200 and body["site"]["name"] == "Kochi"

        # The alternative header, for clients that cannot set Authorization.
        status, body = call(
            "POST",
            "/provision/devices",
            {"name": "sw_bed1", "host": "192.168.1.51"},
            **{"X-Veyviz-Token": TOKEN},
        )
        assert status == 200

        status, body = call("DELETE", "/provision/devices/sw_bed1", **bearer)
        assert status == 200 and body["removed"] == "sw_bed1"

        assert call("GET", "/health")[0] == 401

        client = _WsClient("127.0.0.1", server.port)
        try:
            client.send_raw(b"keepalive", 0x9)  # ping
            pong = client.receive_frame()
            assert pong.opcode == 0xA and pong.payload == b"keepalive"

            client.send_raw(b"", 0x2)  # a binary frame is ignored, not fatal
            client.send({"id": 9, "op": "ping"})
            assert client.receive()["op"] == "pong"

            client.send_raw(b"", 0x8)  # close
            assert client.receive_frame().opcode == 0x8
        finally:
            client.close()
    finally:
        server.stop()


def test_the_server_stops_cleanly_and_twice(house: House) -> None:
    server = LocalServer(house.api, host="127.0.0.1", port=0).start()
    port = server.port
    server.stop()
    server.stop()
    assert port > 0


# ============================================================== hygiene


def test_api_does_not_import_sim() -> None:
    """The hub ships to real hardware. A hub that imported the simulator cannot."""
    source = open(api_module.__file__, encoding="utf-8").read()
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert not any(a.name.split(".")[0] == "sim" for a in node.names)
        if isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] != "sim"


def test_api_reads_no_wall_clock() -> None:
    """Every timestamp the API renders comes from the injected clock."""
    source = open(api_module.__file__, encoding="utf-8").read()
    tree = ast.parse(source)
    banned = {("datetime", "now"), ("datetime", "utcnow"), ("time", "time")}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            value = node.func.value
            if isinstance(value, ast.Name):
                assert (value.id, node.func.attr) not in banned


def test_the_module_never_starts_a_timer(house: House) -> None:
    """An API with a timer is an API doing work nobody asked for."""
    before = len(house.clock._heap)
    house.api.start()
    assert len(house.clock._heap) == before
    house.api.stop()
    assert house.api.sessions() == []


def test_threading_is_only_used_for_the_transport() -> None:
    """The router itself holds a lock and starts nothing.

    A control path that could be waiting on a thread it spawned is a control
    path with a latency distribution nobody can reason about.
    """
    house = House()
    before = threading.active_count()
    for _ in range(20):
        house.switch("sw_bed1.relay1", True)
        house.switch("sw_bed1.relay1", False)
    assert threading.active_count() == before
