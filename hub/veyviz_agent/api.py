"""The local API: a WebSocket for the app, REST for provisioning and diagnostics.

This is the surface the customer's phone talks to, and the one rule that shapes
every line of it is rule 1 of the build contract: **control never traverses the
cloud.**

WHY THAT IS A STRUCTURAL RULE AND NOT A PERFORMANCE TARGET
----------------------------------------------------------
A bedroom light switched from the app over a cloud round trip costs somewhere
between 400 ms and 900 ms on a domestic Indian connection, and rather more when
the ISP is having an evening. A person who taps a light and watches nothing
happen for most of a second reaches for the wall switch, and once they have gone
back to the wall switch they do not come back to the app. The product is over at
that point -- not broken, just quietly unused, which is worse because nobody
files a ticket about it.

So the control path here is: WebSocket frame in over the LAN, JSON decode,
:meth:`ApiModule.control`, ``agent.command``, ESPHome native API out. No DNS, no
TLS to anything outside the house, no cloud module, no import of ``cloud``.
``tests/test_api.py::test_no_control_path_touches_cloud`` traces that path with
``sys.settrace`` and fails if a single frame in it belongs to ``veyviz_agent.
cloud``, ``socket``, ``ssl``, ``http.client`` or ``urllib`` -- and separately
blocks ``veyviz_agent.cloud`` from importing at all while it runs, so a lazily
imported dependency is caught rather than excused.

``cloud.py`` gets to hear about all of this afterwards, from its own queue, on
its own thread. It is never in the way.

TRANSPORT IS THIN ON PURPOSE
----------------------------
:class:`ApiModule` is pure logic: text in, text out, no sockets. Everything that
touches a file descriptor lives in :class:`LocalServer`, about two hundred lines
of :mod:`http.server` plus an RFC 6455 frame codec. That split is what lets the
whole protocol -- provisioning, diagnostics, subscriptions, the control path
itself -- be tested without binding a port, and it is why there is no web
framework in ``requirements-dev.txt``. A stack that cannot run in CI cannot gate
a release, and a hub that needs one cannot boot on an SD card in an electrical
cupboard.

WHAT THE API WILL NOT DO
------------------------
* It will not bind to a public address. :func:`require_local_bind` refuses
  anything that is not loopback or RFC 1918, because a control API reachable
  from the internet is a house that strangers can switch.
* It will not echo a device's encryption key back out, ever, even to an
  authenticated caller. Provisioning writes secrets inwards only.
* It will not refuse a human's tap on a socket or a pooja lamp. ``rules.py``
  refuses to *automate* those two, which is a statement about what the hub may
  decide on its own -- a person pressing a button in the app has decided, and
  second-guessing them would be a different product.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import math
import threading
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import datetime
from enum import Enum
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from typing import Any, Callable, Dict, List, Mapping, Optional, Protocol, Tuple

_LOG = logging.getLogger("veyviz.api")

__all__ = [
    "ApiModule",
    "ApiResponse",
    "Session",
    "MemorySession",
    "LocalServer",
    "Frame",
    "BindRefused",
    "require_local_bind",
    "is_local_address",
    "accept_key",
    "encode_frame",
    "decode_frame",
    "jsonable",
    "encode_state",
    "API_ROOT",
    "WS_GUID",
    "OP_TEXT",
    "OP_BINARY",
    "OP_CLOSE",
    "OP_PING",
    "OP_PONG",
    "DEVICES_CONFIG_KEY",
    "SITE_CONFIG_KEY",
    "MAX_BODY_BYTES",
    "MAX_FRAME_BYTES",
]

#: Every REST route hangs off this. Versioned from the first release: the app
#: on a customer's phone updates when they get round to it, and a hub that can
#: only serve the newest app is a hub that breaks houses on upgrade day.
API_ROOT = "/api/v1"

#: Request bodies larger than this are refused unread. A provisioning payload is
#: a few hundred bytes; anything at this size is either a bug or someone trying
#: to make the hub allocate.
MAX_BODY_BYTES = 64 * 1024

#: Same idea for a WebSocket frame. The app sends commands, not files.
MAX_FRAME_BYTES = 1024 * 1024

#: Store keys. Provisioning is durable state -- an installer who set the site up
#: on Tuesday must not have to do it again after the first power cut.
DEVICES_CONFIG_KEY = "api.devices"
SITE_CONFIG_KEY = "api.site"

#: RFC 6455 handshake constant.
WS_GUID = "258EAFA5-E914-47DA-95CA-5AB0DC85B11F"

OP_CONTINUATION = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA

_LOOPBACK = "127.0.0.1"


# --------------------------------------------------------------------- errors


class BindRefused(ValueError):
    """The API was asked to listen somewhere the public internet can reach."""


# ------------------------------------------------------------------ addresses


def is_local_address(host: str) -> bool:
    """Is ``host`` an address only the house's own network can reach?

    Loopback and the RFC 1918 / RFC 3927 private ranges are local; a routable
    address is not. Hostnames are not resolved -- a name that resolves to a
    private address today can resolve elsewhere tomorrow, and the answer to
    "may I listen here" must not depend on DNS.
    """
    if host in ("", "*"):
        # The wildcard bind is every interface, including whatever the customer's
        # router has forwarded. It is allowed only by explicit opt-in.
        return False
    try:
        address = ip_address(host)
    except ValueError:
        return False
    return bool(address.is_loopback or address.is_private or address.is_link_local)


def require_local_bind(host: str, *, allow_any_interface: bool = False) -> str:
    """Return ``host`` if the API may listen on it, or raise.

    Args:
        host: the bind address.
        allow_any_interface: permit ``0.0.0.0``/``::``. A hub on a flat home
            LAN legitimately wants this so the phone can reach it; it is opt-in
            rather than default because the failure mode of getting it wrong is
            a stranger switching somebody's geyser.

    Raises:
        BindRefused: for a routable address, or for the wildcard without the
            explicit opt-in.
    """
    if host in ("0.0.0.0", "::", "", "*"):
        if allow_any_interface:
            return "0.0.0.0" if host in ("0.0.0.0", "", "*") else "::"
        raise BindRefused(
            f"refusing to bind the control API to {host!r}: that is every "
            "interface, including anything the customer's router forwards. "
            "Pass allow_any_interface=True if the hub really is on a flat home "
            "LAN and you have decided that is acceptable."
        )
    if not is_local_address(host):
        raise BindRefused(
            f"refusing to bind the control API to {host!r}: it is not a "
            "loopback or private address. A control API reachable from the "
            "internet is a house strangers can switch."
        )
    return host


# ------------------------------------------------------------------- encoding


def jsonable(value: Any) -> Any:
    """Best JSON rendering of ``value``, or ``None`` when there is not one.

    ``None`` is the answer for anything this function cannot represent -- which
    is deliberately how ``sim.esphome_api.UNAVAILABLE`` and a NaN both come out.
    Rule 5: an unknown reading is not a number, and it must not be rendered as
    one. :func:`encode_state` turns that ``None`` into an explicit
    ``available: false`` so the app can say "unknown" rather than "0".
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int,)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return jsonable(value.value)
    if isinstance(value, Mapping):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable(item) for item in value]
    if is_dataclass(value) and not isinstance(value, type):
        return jsonable(asdict(value))
    as_dict = getattr(value, "as_dict", None)
    if callable(as_dict):
        try:
            return jsonable(as_dict())
        except Exception:  # pragma: no cover - a bad __repr__ must not 500
            return None
    return None


def encode_state(value: Any) -> Dict[str, Any]:
    """One entity state, with its availability stated rather than implied.

    A disconnected device reads ``UNAVAILABLE`` on this side of the wire (see
    ``APIClient._on_dropped``), and the app must show that as unknown. Sending
    ``{"value": null}`` alone would let a careless client render it as off; the
    explicit flag makes the distinction impossible to miss.
    """
    encoded = jsonable(value)
    return {"value": encoded, "available": encoded is not None}


def _dumps(payload: Any) -> str:
    return json.dumps(jsonable(payload), separators=(",", ":"), sort_keys=True)


# ---------------------------------------------------------------- WebSocket


@dataclass(frozen=True)
class Frame:
    """One decoded WebSocket frame."""

    fin: bool
    opcode: int
    payload: bytes

    @property
    def text(self) -> str:
        return self.payload.decode("utf-8", errors="replace")


def accept_key(key: str) -> str:
    """``Sec-WebSocket-Accept`` for a client's ``Sec-WebSocket-Key``."""
    digest = hashlib.sha1((key.strip() + WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def encode_frame(payload: bytes, opcode: int = OP_TEXT, *, fin: bool = True) -> bytes:
    """Encode one server-to-client frame. Server frames are never masked."""
    header = bytearray()
    header.append((0x80 if fin else 0x00) | (opcode & 0x0F))
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length < 65536:
        header.append(126)
        header += length.to_bytes(2, "big")
    else:
        header.append(127)
        header += length.to_bytes(8, "big")
    return bytes(header) + payload


def decode_frame(
    buffer: bytes, *, expect_mask: bool = True
) -> Tuple[Optional[Frame], bytes]:
    """Pull one frame off the front of ``buffer``.

    Args:
        buffer: bytes read from the socket so far.
        expect_mask: require the frame to be masked. True for the server
            reading a client, which RFC 6455 5.3 makes mandatory; False for
            anything decoding the server's own output, which is never masked.

    Returns:
        ``(frame, remainder)``. ``frame`` is ``None`` when the buffer does not
        yet hold a whole frame, and the buffer is handed back untouched so the
        caller can read more.

    Raises:
        ValueError: an unmasked client frame (an unmasked one is either a broken
            client or a proxy that will corrupt the stream), or a frame over
            :data:`MAX_FRAME_BYTES`.
    """
    if len(buffer) < 2:
        return None, buffer
    first, second = buffer[0], buffer[1]
    fin = bool(first & 0x80)
    opcode = first & 0x0F
    masked = bool(second & 0x80)
    length = second & 0x7F
    offset = 2
    if length == 126:
        if len(buffer) < offset + 2:
            return None, buffer
        length = int.from_bytes(buffer[offset : offset + 2], "big")
        offset += 2
    elif length == 127:
        if len(buffer) < offset + 8:
            return None, buffer
        length = int.from_bytes(buffer[offset : offset + 8], "big")
        offset += 8
    if length > MAX_FRAME_BYTES:
        raise ValueError(f"websocket frame of {length} bytes exceeds the limit")
    if expect_mask and not masked:
        raise ValueError("client frames must be masked (RFC 6455 5.3)")
    mask = b""
    if masked:
        if len(buffer) < offset + 4:
            return None, buffer
        mask = buffer[offset : offset + 4]
        offset += 4
    if len(buffer) < offset + length:
        return None, buffer
    body = bytearray(buffer[offset : offset + length])
    if mask:
        for index in range(length):
            body[index] ^= mask[index % 4]
    return Frame(fin=fin, opcode=opcode, payload=bytes(body)), buffer[offset + length :]


# -------------------------------------------------------------------- session


class Session(Protocol):
    """One connected app.

    Implementations must not block: :meth:`send` is called from whatever thread
    a state update arrived on, and a phone that has walked out of WiFi range
    must not be able to stall the hub's state fan-out.
    """

    remote: str

    def send(self, text: str) -> bool: ...

    def close(self) -> None: ...


class MemorySession:
    """A session that keeps what it was sent. The app's stand-in in tests.

    Also genuinely useful in production diagnostics: a request can subscribe one
    of these, take a snapshot and drop it, without a socket existing.
    """

    def __init__(self, remote: str = _LOOPBACK) -> None:
        self.remote = remote
        self.sent: List[str] = []
        self.closed = False

    def send(self, text: str) -> bool:
        if self.closed:
            return False
        self.sent.append(text)
        return True

    def close(self) -> None:
        self.closed = True

    def messages(self) -> List[Dict[str, Any]]:
        """Everything sent, decoded."""
        return [json.loads(text) for text in self.sent]

    def drain(self) -> List[Dict[str, Any]]:
        out = self.messages()
        self.sent.clear()
        return out


# ------------------------------------------------------------------ responses


@dataclass(frozen=True)
class ApiResponse:
    """One REST answer: a status and a JSON body."""

    status: int
    body: Dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def json(self) -> str:
        return _dumps(self.body)


def _error(status: int, message: str, **detail: Any) -> ApiResponse:
    body: Dict[str, Any] = {"ok": False, "error": message}
    body.update(detail)
    return ApiResponse(status, body)


def _ok(**body: Any) -> ApiResponse:
    payload: Dict[str, Any] = {"ok": True}
    payload.update(body)
    return ApiResponse(200, payload)


# ------------------------------------------------------------------- the API


class ApiModule:
    """The local API, as an agent module. Pure logic: it owns no sockets.

    Registered like any other module::

        api = agent.register("api", ApiModule(token="..."))
        server = LocalServer(api, host="0.0.0.0", allow_any_interface=True)
        server.start()

    Args:
        token: shared secret the app presents as ``Authorization: Bearer ...``
            or as ``{"token": ...}`` on a WebSocket ``hello``. ``None`` means
            the hub has not been provisioned yet -- see :meth:`_authorise`, which
            allows a first-run window from loopback only.
        allow_unauthenticated_reads: let a caller on the loopback interface read
            diagnostics without a token. On by default: a support engineer with
            a shell on the hub can already read everything, so demanding a token
            for it buys nothing and costs a support call.
        history_limit: broadcast messages kept for a session that reconnects.
    """

    #: Injected by ``agent.register``.
    agent: Any = None

    def __init__(
        self,
        *,
        token: Optional[str] = None,
        allow_unauthenticated_reads: bool = True,
        history_limit: int = 200,
    ) -> None:
        self.token = token
        self.allow_unauthenticated_reads = bool(allow_unauthenticated_reads)
        self.history_limit = int(history_limit)

        self._sessions: List[Session] = []
        self._subscribed: List[Session] = []
        self._lock = threading.RLock()
        #: Broadcasts, newest last. The app renders this as its live log.
        self.broadcasts: List[Dict[str, Any]] = []
        #: Counters a diagnostics page and a test both want.
        self.commands_served = 0
        self.requests_served = 0
        self.rejected = 0

    # ------------------------------------------------------- module protocol

    def start(self) -> None:
        """Nothing to schedule.

        Deliberately: the API is driven by whatever the app asks for. An API
        with a timer would be an API doing work nobody requested.
        """

    def stop(self) -> None:
        """Drop every session. The devices keep running; see ``agent.detach``."""
        for session in self.sessions():
            try:
                session.close()
            except Exception:  # pragma: no cover - a dead socket is not an error
                pass
        with self._lock:
            self._sessions.clear()
            self._subscribed.clear()

    def on_state(self, key: str, value: Any) -> None:
        """Fan a device state push out to every subscribed app.

        Straight through: decode, encode, write. No store, no cloud, no
        aggregation. The app's job is to show what the house is doing now, and
        anything inserted here is latency on the one path a customer watches.
        """
        payload = {"op": "state", "key": key}
        payload.update(encode_state(value))
        self._broadcast(payload)

    # --------------------------------------------------------- the app's push

    def send(self, notification: Any) -> bool:
        """Deliver a notification to the app over the LAN.

        Shaped as ``notify.Pusher`` so a site can wire it straight in::

            agent.register("notify", NotifyModule(pusher=api))

        which is the local-first arrangement: the phone on the house WiFi gets
        the alert with no internet involved at all. A phone that is elsewhere is
        the cloud module's problem, and it may be slow about it.
        """
        payload = jsonable(notification)
        if not isinstance(payload, dict):
            payload = {"message": str(getattr(notification, "message", notification))}
        message: Dict[str, Any] = {"op": "notification"}
        message.update(payload)
        self._broadcast(message)
        # True even with nobody connected: the notification is in
        # :attr:`broadcasts` for the app to collect when it opens, and telling
        # notify the push failed would spend its retry budget on a phone that
        # was simply in another room.
        return True

    # ------------------------------------------------------------- sessions

    def attach_session(self, session: Session) -> Session:
        with self._lock:
            if session not in self._sessions:
                self._sessions.append(session)
        return session

    def detach_session(self, session: Session) -> None:
        with self._lock:
            if session in self._sessions:
                self._sessions.remove(session)
            if session in self._subscribed:
                self._subscribed.remove(session)

    def sessions(self) -> List[Session]:
        with self._lock:
            return list(self._sessions)

    def subscribers(self) -> List[Session]:
        with self._lock:
            return list(self._subscribed)

    def _broadcast(self, payload: Dict[str, Any]) -> None:
        text = _dumps(payload)
        self.broadcasts.append(payload)
        if len(self.broadcasts) > self.history_limit:
            del self.broadcasts[: len(self.broadcasts) - self.history_limit]
        for session in self.subscribers():
            try:
                delivered = session.send(text)
            except Exception:  # pragma: no cover - a dead socket is routine
                delivered = False
            if not delivered:
                self.detach_session(session)

    # -------------------------------------------------------- CONTROL PATH

    def control(self, key: str, command: Mapping[str, Any]) -> ApiResponse:
        """Switch something. **This is the whole control path.**

        Everything a customer's tap touches is in this method and in
        ``VeyvizAgent.command`` below it: a dictionary lookup, a format check
        and a native-API write on the local network. There is no store write, no
        cloud handoff, no logging call that could block on a disk, and nothing
        that resolves a hostname.

        Args:
            key: ``device.entity``, e.g. ``"sw_bed1.relay1"``.
            command: the ESPHome domain command -- ``{"state": True}`` for a
                switch, brightness and colour for a light, and so on.

        Returns:
            200 with the entity's state as the hub now sees it, 400 for a
            malformed key, 404 for an entity no device has published, 503 when
            the device is not connected.

        Note:
            Sockets and the pooja lamp are refused *automation* by ``rules.py``.
            They are not refused here. A person tapping a button has decided,
            and a product that argues with a deliberate tap is a product people
            work around.
        """
        agent = self.agent
        if agent is None:
            return _error(503, "the API is not registered on an agent")
        if not isinstance(key, str) or key.count(".") != 1 or key.startswith("."):
            return _error(
                400,
                "key must be 'device.entity'",
                key=key if isinstance(key, str) else None,
            )
        device, _, object_id = key.partition(".")
        if not object_id:
            return _error(400, "key must be 'device.entity'", key=key)

        entities = getattr(agent, "entities", None) or {}
        if entities and key not in entities:
            return _error(404, f"no entity {key!r} on this site", key=key)

        client = (getattr(agent, "clients", None) or {}).get(device)
        if client is None:
            return _error(404, f"no device {device!r} on this site", key=key)
        if not getattr(client, "connected", False):
            # Not queued, on purpose, and the same reasoning as
            # ``VeyvizAgent.command``: a light that switches itself on when the
            # network returns is worse than one that never switched.
            return _error(503, f"{device} is not connected", key=key)

        agent.command(key, **dict(command))
        self.commands_served += 1
        result = encode_state(agent.state_of(key))
        result.update({"ok": True, "key": key})
        return ApiResponse(200, result)

    # ----------------------------------------------------- WebSocket protocol

    def message(self, session: Session, text: str) -> Optional[str]:
        """Handle one WebSocket text frame. Returns the reply, or ``None``.

        The app's message shape::

            {"id": 7, "op": "command", "key": "sw_bed1.relay1", "state": true}

        ``id`` is echoed so the app can correlate. Anything it does not
        understand is answered with an error rather than dropped: a client that
        gets silence cannot tell a rejected command from a lost one, and will
        retry -- which on a control channel means switching something twice.
        """
        try:
            payload = json.loads(text)
        except (ValueError, TypeError):
            return _dumps({"ok": False, "error": "message is not JSON"})
        if not isinstance(payload, dict):
            return _dumps({"ok": False, "error": "message must be a JSON object"})

        op = str(payload.get("op") or "")
        message_id = payload.get("id")
        reply = self._handle_op(session, op, payload)
        if reply is None:
            return None
        if message_id is not None:
            reply = dict(reply)
            reply["id"] = message_id
        return _dumps(reply)

    def _handle_op(
        self, session: Session, op: str, payload: Mapping[str, Any]
    ) -> Optional[Dict[str, Any]]:
        if op == "hello":
            token = payload.get("token")
            if not self._authorise(token, getattr(session, "remote", _LOOPBACK), write=False):
                self.rejected += 1
                return {"ok": False, "op": "hello", "error": "unauthorised"}
            self.attach_session(session)
            return {"ok": True, "op": "hello", "site": self._site_name()}

        if op == "ping":
            return {"ok": True, "op": "pong"}

        if op == "subscribe":
            self.attach_session(session)
            with self._lock:
                if session not in self._subscribed:
                    self._subscribed.append(session)
            return {"ok": True, "op": "subscribe", "states": self._all_states()}

        if op == "unsubscribe":
            with self._lock:
                if session in self._subscribed:
                    self._subscribed.remove(session)
            return {"ok": True, "op": "unsubscribe"}

        if op == "command":
            if not self._authorise(
                payload.get("token"), getattr(session, "remote", _LOOPBACK), write=False
            ):
                self.rejected += 1
                return {"ok": False, "op": "command", "error": "unauthorised"}
            command = {
                str(k): v
                for k, v in payload.items()
                if k not in ("op", "id", "key", "token")
            }
            response = self.control(str(payload.get("key") or ""), command)
            body = dict(response.body)
            body.setdefault("op", "command")
            return body

        if op == "state":
            key = str(payload.get("key") or "")
            body = encode_state(self._state_of(key))
            body.update({"ok": True, "op": "state", "key": key})
            return body

        if op == "snapshot":
            return {"ok": True, "op": "snapshot", "states": self._all_states()}

        return {"ok": False, "error": f"unknown op {op!r}"}

    # ----------------------------------------------------------------- REST

    def rest(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        token: Optional[str] = None,
        remote: str = _LOOPBACK,
    ) -> ApiResponse:
        """Serve one REST request.

        Args:
            method: HTTP verb.
            path: request path, with or without the :data:`API_ROOT` prefix.
            body: already-decoded JSON body, or ``None``.
            token: bearer token the caller presented.
            remote: the caller's IP, which decides what the unprovisioned
                first-run window allows.
        """
        self.requests_served += 1
        verb = method.upper()
        segments = self._segments(path)
        if segments is None:
            return _error(404, f"no route {path!r}")

        write = verb in ("POST", "PUT", "PATCH", "DELETE")
        if not self._authorise(token, remote, write=write):
            self.rejected += 1
            return _error(
                401,
                "unauthorised",
                hint=(
                    "present the site token as 'Authorization: Bearer <token>'"
                    if self.token
                    else "this hub has no site token set; provisioning writes "
                    "are only accepted from the hub itself until one is"
                ),
            )

        route = tuple(segments)
        handler = self._route(verb, route)
        if handler is None:
            return _error(404, f"no route {verb} {path!r}")
        try:
            return handler(route, body if isinstance(body, dict) else {})
        except Exception as exc:  # pragma: no cover - a handler bug is a 500
            _LOG.exception("api handler failed for %s %s", verb, path)
            return _error(500, f"{type(exc).__name__}: {exc}")

    @staticmethod
    def _segments(path: str) -> Optional[List[str]]:
        """Split a path into route segments, with or without the version prefix.

        Both ``/api/v1/health`` and ``/health`` route to the same handler: the
        app always sends the prefix, and an installer with curl always forgets
        it. ``None`` means the path is not ours at all.
        """
        clean = (path or "").split("?", 1)[0].rstrip("/")
        if clean.startswith(API_ROOT):
            clean = clean[len(API_ROOT) :]
        if clean in ("", "/"):
            return []
        if not clean.startswith("/"):
            return None
        return [segment for segment in clean.split("/") if segment]

    def _route(
        self, verb: str, route: Tuple[str, ...]
    ) -> Optional[Callable[[Tuple[str, ...], Dict[str, Any]], ApiResponse]]:
        if not route:
            return self._get_root if verb == "GET" else None
        head = route[0]
        if verb == "GET":
            if head == "health":
                return self._get_health
            if head == "diagnostics":
                return self._get_diagnostics
            if head == "entities":
                return self._get_entities
            if head == "state":
                return self._get_state
            if head == "alerts":
                return self._get_alerts
            if head == "provision":
                return self._get_provision
        if verb == "POST":
            if head == "command":
                return self._post_command
            if head == "provision":
                return self._post_provision
        if verb == "PUT" and head == "provision":
            return self._post_provision
        if verb == "DELETE" and head == "provision":
            return self._delete_provision
        return None

    # --------------------------------------------------------- REST handlers

    def _get_root(self, _route: Tuple[str, ...], _body: Dict[str, Any]) -> ApiResponse:
        return _ok(
            site=self._site_name(),
            api=API_ROOT,
            routes=[
                "GET  /health",
                "GET  /diagnostics",
                "GET  /entities",
                "GET  /state[/<device.entity>]",
                "GET  /alerts",
                "POST /command",
                "GET|POST|DELETE /provision/devices[/<name>]",
                "GET|PUT /provision/site",
            ],
        )

    def _get_health(self, _route: Tuple[str, ...], _body: Dict[str, Any]) -> ApiResponse:
        """Liveness, deliberately cheap and deliberately honest.

        Reports ``degraded`` rather than failing when devices are offline: a hub
        that is up and can see three of its four nodes is a different fact from
        a hub that is down, and collapsing the two is how a monitoring dashboard
        stops meaning anything.
        """
        devices = self._device_health()
        connected = sum(1 for entry in devices.values() if entry["connected"])
        return _ok(
            status="ok" if connected == len(devices) else "degraded",
            site=self._site_name(),
            at=self._now(),
            devices_total=len(devices),
            devices_connected=connected,
            provisioned=self._provisioned(),
        )

    def _get_diagnostics(
        self, _route: Tuple[str, ...], _body: Dict[str, Any]
    ) -> ApiResponse:
        """Everything a support call needs, in one request.

        Module snapshots are collected duck-typed rather than by importing
        anything: a module that can describe itself has a ``snapshot()``, and
        one that cannot simply is not in the list. The API must not grow an
        import of every module in the hub in order to render a page about them.
        """
        modules: Dict[str, Any] = {}
        for name, module in (getattr(self.agent, "modules", None) or {}).items():
            snapshot = getattr(module, "snapshot", None)
            if not callable(snapshot):
                modules[name] = {"snapshot": None}
                continue
            try:
                modules[name] = jsonable(snapshot())
            except Exception as exc:  # pragma: no cover - one bad module only
                modules[name] = {"error": f"{type(exc).__name__}: {exc}"}
        store = getattr(self.agent, "store", None)
        rows = None
        if store is not None and hasattr(store, "row_counts"):
            try:
                rows = store.row_counts()
            except Exception:  # pragma: no cover
                rows = None
        return _ok(
            site=self._site_name(),
            at=self._now(),
            devices=self._device_health(),
            entities=len(getattr(self.agent, "entities", None) or {}),
            modules=modules,
            store_rows=rows,
            sessions=len(self.sessions()),
            subscribers=len(self.subscribers()),
            commands_served=self.commands_served,
            requests_served=self.requests_served,
            rejected=self.rejected,
        )

    def _get_entities(
        self, _route: Tuple[str, ...], _body: Dict[str, Any]
    ) -> ApiResponse:
        entities = getattr(self.agent, "entities", None) or {}
        return _ok(entities={key: kind for key, kind in sorted(entities.items())})

    def _get_state(self, route: Tuple[str, ...], _body: Dict[str, Any]) -> ApiResponse:
        if len(route) == 1:
            return _ok(states=self._all_states())
        key = "/".join(route[1:])
        entities = getattr(self.agent, "entities", None) or {}
        if entities and key not in entities:
            return _error(404, f"no entity {key!r} on this site", key=key)
        body = encode_state(self._state_of(key))
        body.update({"ok": True, "key": key})
        return ApiResponse(200, body)

    def _get_alerts(self, _route: Tuple[str, ...], _body: Dict[str, Any]) -> ApiResponse:
        alerts = getattr(self.agent, "alerts", None)
        raised = alerts() if callable(alerts) else []
        return _ok(alerts=jsonable(raised))

    def _get_provision(
        self, route: Tuple[str, ...], _body: Dict[str, Any]
    ) -> ApiResponse:
        what = route[1] if len(route) > 1 else "status"
        if what == "devices":
            return _ok(devices=self._devices_record())
        if what == "site":
            return _ok(site=self._config(SITE_CONFIG_KEY, {}))
        if what == "status":
            return _ok(
                provisioned=self._provisioned(),
                site=self._site_name(),
                devices=len(self._devices_record()),
                token_set=self.token is not None,
                # Stated so an installer can see the first-run window is still
                # open -- and close it by setting a token -- rather than
                # discovering months later that it never was closed.
                first_run_window_open=self.token is None and not self._provisioned(),
            )
        return _error(404, f"no route /provision/{what}")

    def _post_provision(
        self, route: Tuple[str, ...], body: Dict[str, Any]
    ) -> ApiResponse:
        what = route[1] if len(route) > 1 else ""
        store = getattr(self.agent, "store", None)
        if store is None:
            return _error(503, "this hub has no store; provisioning cannot persist")

        if what == "devices":
            name = str(body.get("name") or "").strip()
            if not name:
                return _error(400, "a device needs a name")
            host = str(body.get("host") or "").strip()
            if not host:
                return _error(400, "a device needs a host")
            devices = dict(self._devices_record())
            record = {
                "name": name,
                "host": host,
                "device_type": str(body.get("device_type") or "unknown"),
                "room": body.get("room"),
                # The key goes to the store and never comes back out. See
                # :meth:`_devices_record`.
                "encryption_key_set": bool(body.get("encryption_key")),
                "added_at": self._now(),
            }
            secrets = dict(self._config("api.device_secrets", {}))
            if body.get("encryption_key"):
                secrets[name] = str(body["encryption_key"])
                store.put_config("api.device_secrets", secrets)
            devices[name] = record
            store.put_config(DEVICES_CONFIG_KEY, devices)
            self._log_event("api.device_provisioned", name=name, host=host)
            return _ok(device=record)

        if what == "site":
            site = dict(self._config(SITE_CONFIG_KEY, {}))
            for key in ("name", "lat", "lon", "timezone", "tariff", "billing_cycle"):
                if key in body:
                    site[key] = body[key]
            store.put_config(SITE_CONFIG_KEY, site)
            self._log_event("api.site_provisioned", **{"site_name": site.get("name")})
            return _ok(site=site)

        if what == "token":
            token = body.get("token")
            if not token or len(str(token)) < 16:
                return _error(
                    400,
                    "a site token must be at least 16 characters -- it is the "
                    "only thing between the house and anyone else on the WiFi",
                )
            self.token = str(token)
            store.put_config("api.token", self.token)
            return _ok(token_set=True)

        return _error(404, f"no route /provision/{what}")

    def _delete_provision(
        self, route: Tuple[str, ...], _body: Dict[str, Any]
    ) -> ApiResponse:
        if len(route) < 3 or route[1] != "devices":
            return _error(404, "no route")
        store = getattr(self.agent, "store", None)
        if store is None:
            return _error(503, "this hub has no store")
        name = route[2]
        devices = dict(self._devices_record())
        if name not in devices:
            return _error(404, f"no provisioned device {name!r}")
        devices.pop(name)
        store.put_config(DEVICES_CONFIG_KEY, devices)
        secrets = dict(self._config("api.device_secrets", {}))
        if secrets.pop(name, None) is not None:
            store.put_config("api.device_secrets", secrets)
        self._log_event("api.device_removed", name=name)
        return _ok(removed=name)

    def _post_command(
        self, _route: Tuple[str, ...], body: Dict[str, Any]
    ) -> ApiResponse:
        """REST control, for scripts and for the diagnostics page.

        The app uses the WebSocket -- it is already open, so there is no
        handshake in front of the light coming on. This exists because a curl
        one-liner is what an installer on a ladder actually has.
        """
        command = {str(k): v for k, v in body.items() if k not in ("key", "token")}
        return self.control(str(body.get("key") or ""), command)

    # -------------------------------------------------------------- plumbing

    def _authorise(self, token: Any, remote: str, *, write: bool) -> bool:
        """Is this caller allowed to do this?

        The policy, and why each half of it exists:

        * With a site token set, every request presents it. ``compare_digest``
          rather than ``==`` because a token check that leaks its own answer
          through timing is not a token check.
        * With no token set the hub is factory fresh, and an installer has to be
          able to provision it before there is a secret to present. That
          first-run window is open only from the hub itself (loopback) and only
          until the site record exists. After that, writes are refused with an
          error that says to set a token -- rather than staying open forever,
          which is how these windows normally end.
        * Reads from loopback are allowed unauthenticated by default. Anybody on
          the loopback interface already has the SD card.
        """
        if self.token is not None:
            return isinstance(token, str) and hmac.compare_digest(token, self.token)
        loopback = self._is_loopback(remote)
        if not write:
            return loopback and self.allow_unauthenticated_reads
        return loopback and not self._provisioned()

    @staticmethod
    def _is_loopback(remote: str) -> bool:
        try:
            return ip_address(remote).is_loopback
        except ValueError:
            return False

    def _provisioned(self) -> bool:
        site = self._config(SITE_CONFIG_KEY, None)
        return isinstance(site, dict) and bool(site)

    def _devices_record(self) -> Dict[str, Any]:
        """Provisioned devices, with every secret stripped.

        The encryption key is stored under a different config key and is never
        returned by any route. A provisioning API that echoes back what it was
        given is a provisioning API that hands the house keys to whoever asks
        second.
        """
        devices = self._config(DEVICES_CONFIG_KEY, {})
        if not isinstance(devices, dict):
            return {}
        clean: Dict[str, Any] = {}
        for name, record in devices.items():
            if isinstance(record, dict):
                clean[str(name)] = {
                    k: v for k, v in record.items() if k != "encryption_key"
                }
        return clean

    def _device_health(self) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for name, client in (getattr(self.agent, "clients", None) or {}).items():
            out[str(name)] = {
                "connected": bool(getattr(client, "connected", False)),
                "connects": int(getattr(client, "connect_count", 0) or 0),
                "drops": int(getattr(client, "drop_count", 0) or 0),
                "last_drop_reason": getattr(client, "last_drop_reason", None),
            }
        return out

    def _all_states(self) -> Dict[str, Dict[str, Any]]:
        entities = getattr(self.agent, "entities", None) or {}
        return {key: encode_state(self._state_of(key)) for key in sorted(entities)}

    def _state_of(self, key: str) -> Any:
        agent = self.agent
        if agent is None or not key:
            return None
        try:
            return agent.state_of(key)
        except Exception:  # pragma: no cover - an unknown key is not a 500
            return None

    def _site_name(self) -> str:
        site = self._config(SITE_CONFIG_KEY, {})
        if isinstance(site, dict) and site.get("name"):
            return str(site["name"])
        return str(getattr(self.agent, "site", "site"))

    def _config(self, key: str, default: Any) -> Any:
        store = getattr(self.agent, "store", None)
        if store is None:
            return default
        try:
            return store.get_config(key, default)
        except Exception:  # pragma: no cover
            return default

    def _log_event(self, kind: str, **fields: Any) -> None:
        """Write a provisioning event. Never called on the control path.

        A control command does not come through here, and that is not an
        oversight: a disk that has gone read-only must not be able to stop a
        light switching.
        """
        store = getattr(self.agent, "store", None)
        clock = getattr(self.agent, "clock", None)
        if store is None or clock is None or not hasattr(store, "log_event"):
            return
        try:
            store.log_event(kind, clock.now, **fields)
        except Exception:  # pragma: no cover
            _LOG.exception("could not log %s", kind)

    def _now(self) -> Optional[datetime]:
        clock = getattr(self.agent, "clock", None)
        return clock.now if clock is not None else None

    def snapshot(self) -> Dict[str, Any]:
        """What the diagnostics page says about the API itself."""
        return {
            "sessions": len(self.sessions()),
            "subscribers": len(self.subscribers()),
            "commands_served": self.commands_served,
            "requests_served": self.requests_served,
            "rejected": self.rejected,
            "token_set": self.token is not None,
            "provisioned": self._provisioned(),
        }

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<ApiModule sessions={len(self.sessions())} "
            f"commands={self.commands_served}>"
        )


# ------------------------------------------------------------------ transport


class _SocketSession:
    """One live WebSocket, wrapped so the API never sees a file descriptor."""

    def __init__(self, connection: Any, remote: str) -> None:
        self._connection = connection
        self.remote = remote
        self._lock = threading.Lock()
        self.closed = False

    def send(self, text: str) -> bool:
        payload = text.encode("utf-8")
        with self._lock:
            if self.closed:
                return False
            try:
                self._connection.sendall(encode_frame(payload, OP_TEXT))
                return True
            except OSError:
                self.closed = True
                return False

    def send_frame(self, payload: bytes, opcode: int) -> bool:
        with self._lock:
            if self.closed:
                return False
            try:
                self._connection.sendall(encode_frame(payload, opcode))
                return True
            except OSError:
                self.closed = True
                return False

    def close(self) -> None:
        with self._lock:
            if self.closed:
                return
            self.closed = True
            try:
                self._connection.sendall(encode_frame(b"", OP_CLOSE))
            except OSError:
                pass


class _Handler(BaseHTTPRequestHandler):
    """REST plus the WebSocket upgrade, on one port.

    One port because an installer configuring a router does not need two, and
    because the app should not have to discover a second one.
    """

    protocol_version = "HTTP/1.1"
    server_version = "veyviz"
    sys_version = ""

    @property
    def api(self) -> ApiModule:
        return self.server.api  # type: ignore[attr-defined]

    # ------------------------------------------------------------- logging

    def log_message(self, fmt: str, *args: Any) -> None:
        # http.server logs to stderr with a wall-clock timestamp. The hub logs
        # through logging, on the injected clock's terms, or not at all.
        _LOG.debug("%s - %s", self.address_string(), fmt % args)

    # --------------------------------------------------------------- verbs

    def do_GET(self) -> None:
        if self._wants_websocket():
            self._serve_websocket()
            return
        self._serve_rest("GET")

    def do_POST(self) -> None:
        self._serve_rest("POST")

    def do_PUT(self) -> None:
        self._serve_rest("PUT")

    def do_DELETE(self) -> None:
        self._serve_rest("DELETE")

    # ---------------------------------------------------------------- REST

    def _serve_rest(self, method: str) -> None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > MAX_BODY_BYTES:
            self._respond(ApiResponse(413, {"ok": False, "error": "body too large"}))
            return
        raw = self.rfile.read(length) if length > 0 else b""
        body: Any = None
        if raw:
            try:
                body = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._respond(
                    ApiResponse(400, {"ok": False, "error": "body is not JSON"})
                )
                return
        response = self.api.rest(
            method,
            self.path,
            body,
            token=self._token(),
            remote=self.client_address[0],
        )
        self._respond(response)

    def _token(self) -> Optional[str]:
        header = self.headers.get("Authorization") or ""
        if header.lower().startswith("bearer "):
            return header[7:].strip()
        return self.headers.get("X-Veyviz-Token")

    def _respond(self, response: ApiResponse) -> None:
        payload = response.json().encode("utf-8")
        self.send_response(response.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        # The app is a native client on the LAN, not a web page. No CORS header
        # is sent, so a page the customer happens to have open cannot script
        # their house from their own browser.
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    # ----------------------------------------------------------- WebSocket

    def _wants_websocket(self) -> bool:
        upgrade = (self.headers.get("Upgrade") or "").lower()
        return upgrade == "websocket" and bool(self.headers.get("Sec-WebSocket-Key"))

    def _serve_websocket(self) -> None:
        key = self.headers.get("Sec-WebSocket-Key") or ""
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept_key(key))
        self.end_headers()
        try:
            self.wfile.flush()
        except OSError:
            return

        session = _SocketSession(self.connection, self.client_address[0])
        api = self.api
        api.attach_session(session)
        buffer = b""
        try:
            while not session.closed:
                chunk = self.connection.recv(4096)
                if not chunk:
                    break
                buffer += chunk
                while True:
                    try:
                        frame, buffer = decode_frame(buffer)
                    except ValueError as exc:
                        _LOG.warning("websocket protocol error: %s", exc)
                        session.close()
                        break
                    if frame is None:
                        break
                    if frame.opcode == OP_CLOSE:
                        session.close()
                        break
                    if frame.opcode == OP_PING:
                        session.send_frame(frame.payload, OP_PONG)
                        continue
                    if frame.opcode == OP_PONG:
                        continue
                    if frame.opcode != OP_TEXT:
                        continue
                    reply = api.message(session, frame.text)
                    if reply is not None:
                        session.send(reply)
        except OSError:
            pass
        finally:
            api.detach_session(session)
            session.close()


class LocalServer:
    """HTTP + WebSocket on one local port, on its own threads.

    Args:
        api: the :class:`ApiModule` that does the thinking.
        host: bind address. Refused unless local -- see :func:`require_local_bind`.
        port: TCP port; ``0`` picks a free one, which is what tests use.
        allow_any_interface: opt in to ``0.0.0.0``.

    The server is a plain threaded socket server rather than an event loop
    because the hub does not have enough clients for that to matter: one phone,
    occasionally two, and an installer's laptop. Threads are what the standard
    library gives us for free, and a dependency-free hub is one that still boots
    in three years.
    """

    def __init__(
        self,
        api: ApiModule,
        *,
        host: str = _LOOPBACK,
        port: int = 0,
        allow_any_interface: bool = False,
    ) -> None:
        self.api = api
        self.host = require_local_bind(host, allow_any_interface=allow_any_interface)
        self._server = ThreadingHTTPServer((self.host, int(port)), _Handler)
        self._server.daemon_threads = True
        self._server.api = api  # type: ignore[attr-defined]
        self._thread: Optional[threading.Thread] = None

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def url(self) -> str:
        host = self.host if ":" not in self.host else f"[{self.host}]"
        return f"http://{host}:{self.port}{API_ROOT}"

    def start(self) -> "LocalServer":
        if self._thread is not None:
            return self
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="veyviz-api",
            daemon=True,
        )
        self._thread.start()
        _LOG.info("local API listening on %s", self.url)
        return self

    def stop(self) -> None:
        """Stop serving. Idempotent, and it must never raise on the way down."""
        try:
            self._server.shutdown()
        except Exception:  # pragma: no cover - already down
            pass
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None

    def __enter__(self) -> "LocalServer":
        return self.start()

    def __exit__(self, *_exc: Any) -> None:
        self.stop()
