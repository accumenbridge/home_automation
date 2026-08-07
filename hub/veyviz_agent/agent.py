"""The hub agent: the one place where Veyviz decides anything.

Attaches to a set of ESPHome native-API connections and runs every Veyviz
module against them. In the simulator those connections are virtual; on a real
site they are a WireGuard-free local LAN. The agent cannot tell the difference,
which is the entire point of the Phase 1 harness.

THE RULE THAT MATTERS MOST IN THIS FILE
---------------------------------------
The agent may only read what arrives over the API. :meth:`attach` receives the
simulator's ``world`` object because the ``Controller`` protocol passes it, and
this class uses it for exactly one thing: the clock. Reading room temperature or
occupancy straight out of the world model would make every scenario a test of
the simulator's physics rather than of the hub's logic -- green, meaningless,
and impossible to notice from the outside. ``_ForbiddenWorld`` makes that
mistake raise instead of pass, and ``test_agent_reads_only_the_api`` proves it.

Structurally implements :class:`sim.controller.Controller` without importing it:
the hub must not depend on the simulator.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional

from veyviz_agent.clock import Clock, RealClock
from veyviz_agent.types import Alert, AlertTier

_LOG = logging.getLogger("veyviz.agent")

__all__ = ["VeyvizAgent", "ForbiddenWorldAccess"]


class ForbiddenWorldAccess(RuntimeError):
    """The agent reached into the simulator instead of reading a sensor."""


class _ForbiddenWorld:
    """Stands in for the simulator's world model and refuses to be used.

    The agent is handed the real world object and immediately throws it away in
    favour of this. Anything that tries to read physics directly gets an
    exception naming the sensor it should have read instead.
    """

    __slots__ = ("_clock",)

    def __init__(self, clock: Any) -> None:
        object.__setattr__(self, "_clock", clock)

    def __getattr__(self, name: str) -> Any:
        raise ForbiddenWorldAccess(
            f"the hub tried to read world.{name} directly. The hub may only use "
            "values that arrive over the device API -- reading the simulator's "
            "physics would make every scenario a test of the simulator rather "
            "than of the hub, and it would not work on real hardware at all."
        )

    def __setattr__(self, name: str, value: Any) -> None:
        raise ForbiddenWorldAccess(f"the hub tried to write world.{name}")


class VeyvizAgent:
    """Owns every Veyviz decision for one site.

    Args:
        site: identifier used in alerts and in anything sent to the cloud.
        store: an open :class:`~veyviz_agent.store.Store`, or None for in-memory.
        clock: injected so the whole hub is testable at simulation speed. In
            production this is a :class:`~veyviz_agent.clock.RealClock`; under
            the harness it is the simulator's virtual clock, and no module below
            may read wall time by any other route.
        config: site configuration -- rooms, loads, tariff, thresholds.
    """

    name = "veyviz"

    def __init__(
        self,
        *,
        site: str = "site",
        store: Any = None,
        clock: Optional[Clock] = None,
        config: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.site = site
        self.config: Dict[str, Any] = dict(config or {})
        self.clock: Clock = clock or RealClock()
        self.store = store
        self.clients: Dict[str, Any] = {}
        self.modules: Dict[str, Any] = {}

        self._alerts: List[Dict[str, Any]] = []
        self._tick_handles: List[Any] = []
        self._attached = False
        #: Populated by :meth:`attach` from the device entity lists. This is the
        #: hub's entire picture of the house: what the devices said they have.
        self.entities: Dict[str, str] = {}

    # ------------------------------------------------------------------ attach

    def attach(self, world: Any = None, clients: Optional[Dict[str, Any]] = None) -> None:
        """Connect to the devices and start the periodic work.

        ``world`` is accepted because the Controller protocol passes it, and is
        used for nothing but the clock -- see the module docstring.
        """
        if world is not None and self.clock is None:
            self.clock = world.clock
        if world is not None and isinstance(self.clock, RealClock):
            clock = getattr(world, "clock", None)
            if clock is not None:
                self.clock = clock
        self.world = _ForbiddenWorld(self.clock)

        self.clients = dict(clients or {})
        for device_name, client in self.clients.items():
            self._bind(device_name, client)

        self._start_modules()
        self._attached = True
        _LOG.info("veyviz agent attached to %d device(s)", len(self.clients))

    def _bind(self, device_name: str, client: Any) -> None:
        """Subscribe to one device and record what it says it has."""
        try:
            for descriptor in client.list_entities():
                self.entities[f"{device_name}.{descriptor['object_id']}"] = descriptor["kind"]
        except Exception:  # a device may be offline at attach; it will reconnect
            _LOG.warning("could not enumerate %s yet", device_name)
        client.on_state(lambda update, d=device_name: self._on_state(d, update))

    def _on_state(self, device: str, update: Any) -> None:
        """Fan one pushed state update out to every interested module."""
        key = f"{device}.{update.object_id}"
        for module in self.modules.values():
            handler = getattr(module, "on_state", None)
            if handler is not None:
                handler(key, update.state)

    def _start_modules(self) -> None:
        for module in self.modules.values():
            start = getattr(module, "start", None)
            if start is not None:
                start()

    def register(self, name: str, module: Any) -> Any:
        """Attach a module. Modules are plain objects with optional hooks."""
        self.modules[name] = module
        setattr(module, "agent", self)
        if self._attached:
            start = getattr(module, "start", None)
            if start is not None:
                start()
        return module

    def detach(self) -> None:
        """Stop cleanly. Must leave the devices running.

        Killing the hub is a supported state, not an incident: the wall switch
        keeps working, so this tears down timers and nothing else.
        """
        for handle in self._tick_handles:
            self.clock.cancel(handle)
        self._tick_handles.clear()
        for module in self.modules.values():
            stop = getattr(module, "stop", None)
            if stop is not None:
                stop()
        self._attached = False

    # ------------------------------------------------------------------ timing

    def every(self, period: float, callback: Callable[[], None], *, name: str = "") -> Any:
        """Schedule periodic work on the injected clock."""
        handle = self.clock.every(period, callback, name=name or "agent")
        self._tick_handles.append(handle)
        return handle

    @property
    def now(self) -> Any:
        return self.clock.now

    # ------------------------------------------------------------------ device

    def state_of(self, key: str) -> Any:
        """Last state the hub saw for ``device.entity``.

        Reads the API client's cache, which goes UNAVAILABLE the moment a
        connection drops -- so a disconnected device reads as unknown rather
        than as its last value, on this side of the wire too.
        """
        device, _, object_id = key.partition(".")
        client = self.clients.get(device)
        if client is None:
            return None
        return client.state_of(object_id)

    def command(self, key: str, **command: Any) -> None:
        """Switch something. The only actuation path in the hub.

        Every module that legitimately switches a load comes through here, which
        is what makes ``test_llm_cannot_actuate`` a check on one function rather
        than an audit of the whole tree.
        """
        device, _, object_id = key.partition(".")
        client = self.clients.get(device)
        if client is None:
            _LOG.warning("command to unknown device %s", device)
            return
        if not client.connected:
            # Never queue a control command that might fire hours later. A light
            # that switches itself on when the network returns is worse than one
            # that never switched at all.
            _LOG.warning("dropping command to %s: not connected", key)
            return
        client.send_command(object_id, **command)

    # ------------------------------------------------------------------ alerts

    def raise_alert(self, alert: Alert) -> Optional[Dict[str, Any]]:
        """Record an alert, after the notification policy has had its say.

        Returns the alert if it was accepted, None if policy suppressed it.
        Modules call this rather than notifying directly, so the monthly cap
        cannot be bypassed by a module that forgot it existed.
        """
        if alert.at is None:
            alert.at = self.clock.now
        if alert.site is None:
            alert.site = self.site
        notify = self.modules.get("notify")
        if notify is not None:
            accepted = notify.submit(alert)
            if not accepted:
                return None
        payload = alert.as_dict()
        self._alerts.append(payload)
        return payload

    def alerts(self) -> List[Dict[str, Any]]:
        """Alerts raised so far, oldest first. Read by the scenario runner."""
        return list(self._alerts)

    def alerts_of(self, alert_type: str) -> List[Dict[str, Any]]:
        return [a for a in self._alerts if a.get("type") == alert_type]

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<VeyvizAgent site={self.site!r} devices={len(self.clients)} "
            f"modules={sorted(self.modules)}>"
        )
