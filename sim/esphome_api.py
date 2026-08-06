"""In-process model of the ESPHome native API.

A virtual device must be indistinguishable from a real one as far as the hub is
concerned.  That means the same surface, not merely the same values:

* entity discovery (``ListEntitiesRequest`` -> one response per entity)
* state subscription and push updates
* domain command messages (switch/light/climate/button/number/select)
* user-defined services (``ExecuteServiceRequest``)
* a connection lifecycle with a noise-encryption handshake, drops and
  reconnects with backoff

Rule 5 of the architecture -- *silence beats a wrong number* -- is enforced
here: :data:`UNAVAILABLE` is a first-class state.  A sensor outside its valid
domain publishes ``UNAVAILABLE``; it never publishes a plausible-looking guess.
Real ESPHome signals this with a NaN state and the ``missing_state`` flag, which
is exactly what :meth:`Entity.publish` sets.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, Iterable, List, Optional

__all__ = [
    "UNAVAILABLE",
    "Unavailable",
    "EntityKind",
    "Entity",
    "StateUpdate",
    "ConnectionState",
    "APIError",
    "AuthenticationError",
    "NotConnectedError",
    "DeviceInfo",
    "APIServer",
    "APIClient",
    "esphome_object_id",
    "EntityNamingError",
    "AIOESPHOMEAPI_BACKOFF",
]

#: aioesphomeapi retries at ``round(min(1.8 ** min(tries, 10), 60))`` seconds.
#: Reproduced rather than invented, so a reconnect scenario measures the delay
#: the hub will really wait rather than one we found convenient.
AIOESPHOMEAPI_BACKOFF = (2.0, 3.0, 6.0, 10.0, 19.0, 34.0, 60.0)


class Unavailable:
    """Sentinel for "this reading is not trustworthy right now".

    Falsy, never equal to a number, and prints as ``unavailable``.  Any
    arithmetic on it raises -- which is the point: a caller that tries to
    average an unavailable reading into a total gets an exception rather than
    a silently wrong rupee figure.
    """

    _instance: Optional["Unavailable"] = None

    def __new__(cls) -> "Unavailable":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "unavailable"

    __str__ = __repr__

    def __eq__(self, other: object) -> bool:
        return other is self

    def __hash__(self) -> int:
        return hash("veyviz.unavailable")

    def _blocked(self, *_args: object, **_kwargs: object) -> "Unavailable":
        raise TypeError(
            "arithmetic on an unavailable reading -- "
            "check `is UNAVAILABLE` before using a sensor value"
        )

    __add__ = __radd__ = __sub__ = __rsub__ = _blocked
    __mul__ = __rmul__ = __truediv__ = __rtruediv__ = _blocked
    __lt__ = __le__ = __gt__ = __ge__ = _blocked
    __float__ = __int__ = _blocked


UNAVAILABLE = Unavailable()


class EntityKind(str, Enum):
    """The ESPHome entity domains the Veyviz devices use."""

    SENSOR = "sensor"
    BINARY_SENSOR = "binary_sensor"
    TEXT_SENSOR = "text_sensor"
    SWITCH = "switch"
    LIGHT = "light"
    BUTTON = "button"
    NUMBER = "number"
    SELECT = "select"
    CLIMATE = "climate"
    LOCK = "lock"
    COVER = "cover"
    VALVE = "valve"


#: ESPHome keeps letters, digits, hyphen and underscore; everything else
#: becomes an underscore.
_DISALLOWED_OBJECT_ID_CHARS = re.compile(r"[^a-zA-Z0-9-_]")


def esphome_object_id(name: str) -> str:
    """Derive an object_id from an entity name exactly as ESPHome does.

    ESPHome has no ``object_id:`` key: the object_id is sanitised from ``name``
    one character at a time -- space becomes underscore, A-Z become lowercase,
    anything else becomes an underscore -- and ``id:`` never crosses the wire.
    So the name a customer sees *is* the wire identity, which is why Veyviz
    firmware uses fixed canonical English names on the device and does the
    friendly per-room naming in the hub. Per-install names would mean per-install
    object_ids, and nothing downstream could be diffed against a manifest.
    """
    # Transcribed from esphome/helpers.py: sanitize(snake_case(name)), which in
    # turn mirrors str_sanitize(str_snake_case(...)) in helpers.cpp. Note that a
    # hyphen survives sanitisation -- an earlier hand-rolled version replaced it
    # with an underscore and would have diverged on any hyphenated name.
    snake = name.replace(" ", "_").lower()
    return _DISALLOWED_OBJECT_ID_CHARS.sub("_", snake)


class EntityNamingError(ValueError):
    """An object_id that real ESPHome would not produce from the given name."""


def entity_key(object_id: str, kind: EntityKind) -> int:
    """Stable 32-bit entity key.

    ESPHome derives the key from the object id; the hub uses it to correlate
    state messages with entities.  The exact hash does not need to match real
    firmware, but it must be stable across runs or nothing is reproducible.
    """
    digest = hashlib.sha1(f"{kind.value}.{object_id}".encode()).digest()
    return int.from_bytes(digest[:4], "big")


@dataclass
class Entity:
    """One ESPHome entity.

    ``state`` is whatever the domain calls for: ``bool`` for switches and binary
    sensors, ``float`` for sensors and numbers, ``str`` for text sensors and
    selects, a ``dict`` for climate.  :data:`UNAVAILABLE` is legal for all of
    them and is how a device says "I do not know".
    """

    object_id: str
    name: str
    kind: EntityKind
    state: Any = UNAVAILABLE
    device_class: Optional[str] = None
    state_class: Optional[str] = None
    unit_of_measurement: Optional[str] = None
    accuracy_decimals: Optional[int] = None
    icon: Optional[str] = None
    assumed_state: bool = False
    entity_category: Optional[str] = None
    disabled_by_default: bool = False
    #: Domain specific descriptors (e.g. select options, number min/max).
    options: Dict[str, Any] = field(default_factory=dict)
    key: int = 0
    _server: Optional["APIServer"] = field(default=None, repr=False, compare=False)
    #: Invoked when the hub sends a command for this entity.
    command_handler: Optional[Callable[[Dict[str, Any]], None]] = field(
        default=None, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        if not self.key:
            self.key = entity_key(self.object_id, self.kind)

    # ------------------------------------------------------------------ state

    @property
    def available(self) -> bool:
        return self.state is not UNAVAILABLE

    def publish(self, value: Any) -> None:
        """Publish a new state, notifying subscribers if it changed.

        ``None`` is coerced to :data:`UNAVAILABLE`: a device that has nothing
        meaningful to say says nothing meaningful, loudly.
        """
        if value is None:
            value = UNAVAILABLE
        if _same_state(self.state, value):
            return
        self.state = value
        if self._server is not None:
            self._server._notify(self)

    def publish_unavailable(self) -> None:
        self.publish(UNAVAILABLE)

    # --------------------------------------------------------------- metadata

    def descriptor(self) -> Dict[str, Any]:
        """Discovery payload -- the ``ListEntitiesResponse`` equivalent.

        Also the canonical shape used by the Phase 2 acceptance test that diffs
        simulated entities against compiled ESPHome entity lists, so it must not
        include anything runtime-dependent.
        """
        out: Dict[str, Any] = {
            "object_id": self.object_id,
            "name": self.name,
            "kind": self.kind.value,
            "key": self.key,
        }
        for attr in (
            "device_class",
            "state_class",
            "unit_of_measurement",
            "accuracy_decimals",
            "icon",
            "entity_category",
        ):
            value = getattr(self, attr)
            if value is not None:
                out[attr] = value
        if self.assumed_state:
            out["assumed_state"] = True
        if self.disabled_by_default:
            out["disabled_by_default"] = True
        if self.options:
            out["options"] = dict(self.options)
        return out

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Entity {self.kind.value}.{self.object_id}={self.state!r}>"


def _same_state(a: Any, b: Any) -> bool:
    if a is UNAVAILABLE or b is UNAVAILABLE:
        return a is b
    if isinstance(a, float) and isinstance(b, float):
        return abs(a - b) < 1e-9
    if isinstance(a, dict) and isinstance(b, dict):
        return a == b
    return a == b


@dataclass(frozen=True)
class StateUpdate:
    """A pushed state message."""

    key: int
    object_id: str
    kind: EntityKind
    state: Any
    timestamp: Any = None


class ConnectionState(str, Enum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    HANDSHAKE = "handshake"
    CONNECTED = "connected"


class APIError(RuntimeError):
    """Base class for native-API faults."""


class AuthenticationError(APIError):
    """Wrong or missing encryption key."""


class NotConnectedError(APIError):
    """A request was made on a connection that is not up."""


@dataclass(frozen=True)
class DeviceInfo:
    name: str
    model: str
    mac_address: str
    esphome_version: str
    project_name: str = "veyviz"
    project_version: str = "0.1.0"
    friendly_name: str = ""
    api_encryption_supported: bool = True

    def as_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "model": self.model,
            "mac_address": self.mac_address,
            "esphome_version": self.esphome_version,
            "project_name": self.project_name,
            "project_version": self.project_version,
            "friendly_name": self.friendly_name or self.name,
        }


class APIServer:
    """The device side of the native API.

    Owns the entity registry and the list of connected clients.  Crucially it
    owns *nothing else*: a device's behaviour must not depend on whether anyone
    is connected.  The wall-switch reflex runs on the ESP32, so pulling every
    client off this server has to leave the relay logic untouched.
    """

    def __init__(
        self,
        device_info: DeviceInfo,
        *,
        encryption_key: Optional[str] = None,
    ) -> None:
        self.device_info = device_info
        self.encryption_key = encryption_key
        self._entities: Dict[str, Entity] = {}
        self._by_key: Dict[int, Entity] = {}
        self._clients: List["APIClient"] = []
        self._services: Dict[str, Callable[..., Any]] = {}
        #: Set false when the radio is down; connections cannot be made and
        #: existing ones are dropped.
        self.link_up: bool = True

    # --------------------------------------------------------------- entities

    def register(self, entity: Entity) -> Entity:
        if entity.object_id in self._entities:
            raise ValueError(f"duplicate entity object_id {entity.object_id!r}")
        entity._server = self
        self._entities[entity.object_id] = entity
        self._by_key[entity.key] = entity
        return entity

    def add(
        self,
        object_id: str,
        name: str,
        kind: EntityKind,
        **kwargs: Any,
    ) -> Entity:
        """Convenience constructor used by the virtual device builders."""
        return self.register(Entity(object_id=object_id, name=name, kind=kind, **kwargs))

    @property
    def entities(self) -> Dict[str, Entity]:
        return dict(self._entities)

    def entity(self, object_id: str) -> Entity:
        try:
            return self._entities[object_id]
        except KeyError:
            raise KeyError(
                f"{self.device_info.name}: no entity {object_id!r}; "
                f"have {sorted(self._entities)}"
            ) from None

    def entity_by_key(self, key: int) -> Entity:
        return self._by_key[key]

    def list_entities(self) -> List[Dict[str, Any]]:
        """``ListEntitiesRequest`` -- discovery payload for every entity."""
        return [e.descriptor() for e in self._sorted_entities()]

    def entity_manifest(self) -> List[Dict[str, Any]]:
        """Discovery payload with runtime-varying fields stripped.

        This is what the Phase 2 test diffs against the entity list produced by
        compiling the real ESPHome YAML.
        """
        manifest = []
        for descriptor in self.list_entities():
            trimmed = {k: v for k, v in descriptor.items() if k != "key"}
            manifest.append(trimmed)
        return manifest

    def _sorted_entities(self) -> Iterable[Entity]:
        return sorted(self._entities.values(), key=lambda e: (e.kind.value, e.object_id))

    # --------------------------------------------------------------- services

    def register_service(self, name: str, handler: Callable[..., Any]) -> None:
        """Register a user-defined service (``api: services:`` in YAML)."""
        self._services[name] = handler

    @property
    def services(self) -> List[str]:
        return sorted(self._services)

    def execute_service(self, name: str, **kwargs: Any) -> Any:
        try:
            handler = self._services[name]
        except KeyError:
            raise APIError(
                f"{self.device_info.name}: no service {name!r}; have {self.services}"
            ) from None
        return handler(**kwargs)

    # --------------------------------------------------------------- commands

    def send_command(self, object_id: str, **command: Any) -> None:
        """Deliver a domain command message to an entity.

        Mirrors ``SwitchCommandRequest`` / ``LightCommandRequest`` / etc.  The
        entity's ``command_handler`` decides what actually happens -- a virtual
        relay drives its load, a virtual climate entity retimes its compressor.
        """
        entity = self.entity(object_id)
        if entity.command_handler is None:
            raise APIError(f"entity {object_id!r} accepts no commands")
        entity.command_handler(dict(command))

    # ------------------------------------------------------------ connections

    def connect(self, client: "APIClient") -> None:
        if not self.link_up:
            raise NotConnectedError(f"{self.device_info.name}: radio down")
        if self.encryption_key and client.encryption_key != self.encryption_key:
            raise AuthenticationError(
                f"{self.device_info.name}: noise handshake failed -- wrong API key"
            )
        if client not in self._clients:
            self._clients.append(client)

    def disconnect(self, client: "APIClient") -> None:
        if client in self._clients:
            self._clients.remove(client)

    def drop_all(self, reason: str = "link down") -> None:
        """Force every client off -- what a WiFi drop or reboot looks like."""
        for client in list(self._clients):
            client._on_dropped(reason)
        self._clients.clear()

    @property
    def client_count(self) -> int:
        return len(self._clients)

    def _notify(self, entity: Entity) -> None:
        update = StateUpdate(
            key=entity.key,
            object_id=entity.object_id,
            kind=entity.kind,
            state=entity.state,
        )
        for client in list(self._clients):
            client._on_state(update)


class APIClient:
    """The hub side of one native-API connection.

    Phase 3's ``veyviz_agent`` talks to devices through this object, so a test
    can kill the client and prove the device carries on regardless.
    """

    def __init__(
        self,
        server: APIServer,
        *,
        clock: Any = None,
        encryption_key: Optional[str] = None,
        reconnect_backoff: Iterable[float] = AIOESPHOMEAPI_BACKOFF,
    ) -> None:
        self.server = server
        self.clock = clock
        self.encryption_key = encryption_key or server.encryption_key
        self.state = ConnectionState.DISCONNECTED
        self.states: Dict[str, Any] = {}
        self.entities: List[Dict[str, Any]] = []
        self._listeners: List[Callable[[StateUpdate], None]] = []
        self._connect_listeners: List[Callable[[ConnectionState], None]] = []
        self._backoff = list(reconnect_backoff)
        self._attempt = 0
        self._auto_reconnect = False
        self._retry_handle = None
        #: Counters a scenario can assert on.
        self.connect_count = 0
        self.drop_count = 0
        self.last_drop_reason: Optional[str] = None

    # ---------------------------------------------------------------- session

    def connect(self, *, subscribe: bool = True) -> None:
        self._set_state(ConnectionState.CONNECTING)
        self._set_state(ConnectionState.HANDSHAKE)
        self.server.connect(self)
        self._set_state(ConnectionState.CONNECTED)
        self.connect_count += 1
        self._attempt = 0
        self.entities = self.server.list_entities()
        if subscribe:
            self.subscribe_states()

    def disconnect(self) -> None:
        self._auto_reconnect = False
        if self._retry_handle is not None and self.clock is not None:
            self.clock.cancel(self._retry_handle)
            self._retry_handle = None
        self.server.disconnect(self)
        self._set_state(ConnectionState.DISCONNECTED)

    @property
    def connected(self) -> bool:
        return self.state is ConnectionState.CONNECTED

    def enable_auto_reconnect(self) -> None:
        """Retry with backoff after a drop, the way ESPHome's client does."""
        self._auto_reconnect = True

    # -------------------------------------------------------------- discovery

    def list_entities(self) -> List[Dict[str, Any]]:
        self._require_connection()
        self.entities = self.server.list_entities()
        return self.entities

    def subscribe_states(self) -> None:
        self._require_connection()
        for entity in self.server._sorted_entities():
            self.states[entity.object_id] = entity.state

    def on_state(self, callback: Callable[[StateUpdate], None]) -> None:
        self._listeners.append(callback)

    def on_connection_change(self, callback: Callable[[ConnectionState], None]) -> None:
        self._connect_listeners.append(callback)

    def state_of(self, object_id: str) -> Any:
        """Last state the hub saw.  Unknown entities read ``UNAVAILABLE``."""
        return self.states.get(object_id, UNAVAILABLE)

    # --------------------------------------------------------------- commands

    def send_command(self, object_id: str, **command: Any) -> None:
        self._require_connection()
        self.server.send_command(object_id, **command)

    def switch_command(self, object_id: str, state: bool) -> None:
        self.send_command(object_id, state=bool(state))

    def execute_service(self, name: str, **kwargs: Any) -> Any:
        self._require_connection()
        return self.server.execute_service(name, **kwargs)

    # ---------------------------------------------------------------- plumbing

    def _require_connection(self) -> None:
        if not self.connected:
            raise NotConnectedError(
                f"{self.server.device_info.name}: connection is {self.state.value}"
            )

    def _set_state(self, state: ConnectionState) -> None:
        if self.state is state:
            return
        self.state = state
        for callback in list(self._connect_listeners):
            callback(state)

    def _on_state(self, update: StateUpdate) -> None:
        self.states[update.object_id] = update.state
        for callback in list(self._listeners):
            callback(update)

    def _on_dropped(self, reason: str) -> None:
        self.drop_count += 1
        self.last_drop_reason = reason
        # Every cached value is now a guess. From this side a radio drop (chip
        # alive, relay genuinely still closed) and a power loss (contact open)
        # are indistinguishable -- and that is exactly the discrimination that
        # decides whether the hub believes a 3 kW element is drawing current.
        # Silence beats a wrong number on the hub's side of the wire too.
        for object_id in self.states:
            self.states[object_id] = UNAVAILABLE
        self._set_state(ConnectionState.DISCONNECTED)
        if self._auto_reconnect and self.clock is not None:
            self._schedule_retry()

    def _schedule_retry(self) -> None:
        delay = self._backoff[min(self._attempt, len(self._backoff) - 1)]
        self._attempt += 1

        def _try() -> None:
            self._retry_handle = None
            if not self._auto_reconnect or self.connected:
                return
            try:
                self.connect()
            except APIError:
                self._schedule_retry()

        self._retry_handle = self.clock.after(delay, _try, name="api-reconnect")
