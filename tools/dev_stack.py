#!/usr/bin/env python3
"""Run the simulated house -- and optionally a real hub on top of it -- live.

``python -m sim.runner`` runs a scenario to completion in a few hundred
milliseconds of virtual time and exits.  That is the right shape for a gate and
the wrong shape for ``docker compose up``, which promises a *stack you can watch
and poke at*.  This file is the difference: the same world, the same virtual
nodes and the same hub agent, driven by a loop that trades one virtual tick for
one real interval so the house keeps running until you stop it.

Two subcommands, and the split is a statement rather than a convenience:

``house``
    The virtual house with **nothing attached** -- ``NullController``, exactly
    as every non-``requires: [hub]`` scenario runs.  Rule 2 of the architecture
    says a device makes no decisions and the three reflexes that must survive a
    dead hub live on the node; this is that claim, running, with no hub in the
    container to help it.

``hub``
    The same house with a real :class:`~veyviz_agent.agent.VeyvizAgent` built by
    ``veyviz_agent.site.build_agent`` from the same install survey, and the
    hub's local API served on a port.  This is what the phone client talks to.

WHY THE HUB CONTAINER CARRIES ITS OWN HOUSE
-------------------------------------------
``sim/esphome_api.py`` is an in-process model of the ESPHome native API: the
message surface, the entity semantics and the reconnect behaviour, with no
socket anywhere in it.  That is deliberate -- what has to be faithful is what
the hub *sees*, and a hand-rolled wire protocol would be a second thing to keep
true.  The consequence is that a hub in one container cannot dial a simulator in
another, so ``docker compose up`` runs two houses: one with nothing attached and
one with the hub attached.  They demonstrate different claims, which is why both
are worth a container.

TIME
----
The clock is still :class:`sim.clock.VirtualClock`; nothing here reads the host
clock except the pacing loop, and ``tools/`` is outside the wall-clock ban for
exactly that reason (see ``tools/check_no_wallclock.py``).  ``--speed`` is the
ratio of virtual seconds to real ones: the default 60 runs a virtual minute per
real second, so a day of house behaviour goes past in twenty-four minutes.
``--speed 1`` is real time.

Usage::

    python3 tools/dev_stack.py house --house default --speed 60
    python3 tools/dev_stack.py hub --house default --speed 60 --port 8123
    python3 tools/dev_stack.py hub --bind 0.0.0.0 --port 8123   # what the container runs
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from sim.clock import VirtualClock  # noqa: E402
from sim.controller import Controller, NullController  # noqa: E402
from sim.devices import DEVICE_TYPES  # noqa: E402
from sim.esphome_api import APIClient, APIError  # noqa: E402
from sim.world.world import World  # noqa: E402

__all__ = ["LiveHouse", "build_hub_controller", "main"]

_LOG = logging.getLogger("veyviz.dev")

#: Virtual seconds per step.  The world integrates on this and the clock uses it
#: as ``max_step``, so a slow real box does not silently coarsen the physics.
DEFAULT_TICK_S = 1.0

#: Virtual seconds per real second.
DEFAULT_SPEED = 60.0


class LiveHouse:
    """A world, its virtual nodes and a controller, advanced in real time.

    Args:
        house: house file stem under ``sim/world/houses``.
        controller: what to attach.  ``None`` means ``NullController`` -- the
            house running with nothing in charge of it.
        tick: virtual seconds per step.
        speed: virtual seconds per real second.
        seed: world seed, so two runs of the dev stack tell the same story.
    """

    def __init__(
        self,
        house: str = "default",
        *,
        controller: Optional[Controller] = None,
        tick: float = DEFAULT_TICK_S,
        speed: float = DEFAULT_SPEED,
        seed: int = 0,
    ) -> None:
        if speed <= 0:
            raise ValueError("--speed must be positive")
        self.house = house
        self.tick = float(tick)
        self.speed = float(speed)
        self.controller: Controller = controller or NullController()
        self.clock = VirtualClock(max_step=self.tick)
        self.world = World.from_house(
            house, self.clock, seed=seed, overrides={"tick": self.tick}
        )
        self.devices: Dict[str, Any] = {}
        self.clients: Dict[str, APIClient] = {}
        self._running = False
        self._stopped = False

    # ------------------------------------------------------------------ build

    def start(self) -> "LiveHouse":
        self.world.start()
        self._build_devices()
        self._connect_clients()
        # The nodes are powered from the circuits they switch, so a KSEB cut
        # takes the ESP32s with it.  The harness does exactly this; without it
        # an outage in the dev stack would leave the nodes cheerfully running.
        self.clock.every(self.tick, self._sync_device_power, name="dev-supply-sync")
        self.controller.attach(self.world, self.clients)
        _LOG.info(
            "house %r up: %d node(s), controller=%s, %.0fx real time",
            self.house,
            len(self.devices),
            getattr(self.controller, "name", type(self.controller).__name__),
            self.speed,
        )
        return self

    def _build_devices(self) -> None:
        for name, spec in (self.world.config.get("devices") or {}).items():
            spec = dict(spec or {})
            factory = DEVICE_TYPES.get(str(spec.get("type")))
            if factory is None:
                raise SystemExit(
                    f"device {name!r} has type {spec.get('type')!r}; "
                    f"known types are {sorted(DEVICE_TYPES)}"
                )
            device = factory(name, self.world, config=spec)
            self.world.register_device(device)
            self.devices[name] = device

    def _connect_clients(self) -> None:
        for name, device in self.devices.items():
            client = APIClient(device.api, clock=self.clock)
            client.enable_auto_reconnect()
            try:
                client.connect()
            except APIError:  # pragma: no cover - a node built with no radio
                _LOG.warning("node %s did not accept a connection yet", name)
            self.clients[name] = client

    def _sync_device_power(self) -> None:
        supply = self.world.grid.supply_present
        for device in self.devices.values():
            if supply and not device.powered:
                device.power_restore()
            elif not supply and device.powered:
                device.power_loss()

    # -------------------------------------------------------------- the loop

    def status(self) -> str:
        """One line a person can read out of ``docker compose logs``."""
        rooms = ", ".join(
            f"{name} {room.temperature:.1f}C/{room.humidity:.0f}%"
            for name, room in sorted(self.world.rooms.items())
        )
        on = sorted(
            name for name, load in self.world.loads.items() if getattr(load, "on", False)
        )
        tank = self.world.tank
        return (
            f"{self.clock.now:%Y-%m-%d %H:%M} "
            f"supply={'on' if self.world.grid.supply_present else 'OUT'} "
            f"{self.world.total_power_w():.0f}W "
            f"tank={tank.level_l:.0f}/{tank.capacity_l:.0f}L "
            f"on=[{','.join(on) if on else '-'}] {rooms}"
        )

    def run(self, *, report_every_s: float = 900.0, for_s: float = 0.0) -> None:
        """Advance the clock in step with real time.

        Args:
            report_every_s: virtual seconds between status lines.
            for_s: stop after this many *real* seconds. ``0`` runs until
                :meth:`stop` is called, which is what a signal handler does.

        One loop, whether it is bounded or not, so that `make dev-stack-smoke`
        and CI exercise the code the container runs rather than a second path
        written to be checked.
        """
        self._running = True
        period = self.tick / self.speed
        deadline = time.monotonic() + for_s if for_s > 0 else None
        next_at = time.monotonic()
        since_report = 0.0
        print(self.status(), flush=True)
        while self._running:
            if deadline is not None and time.monotonic() >= deadline:
                break
            self.clock.advance(self.tick)
            since_report += self.tick
            if since_report >= report_every_s:
                since_report = 0.0
                print(self.status(), flush=True)
            next_at += period
            delay = next_at - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            else:
                # The box could not keep up with this ``--speed``.  Reset the
                # phase rather than accumulating the debt: catching up would run
                # the house at full tilt for as long as it takes, which is a
                # worse thing to watch than a stack that has quietly slowed down.
                next_at = time.monotonic()

    def stop(self) -> None:
        """Tear down. Idempotent: a SIGTERM calls it and so does the exit path."""
        self._running = False
        if self._stopped:
            return
        self._stopped = True
        detach = getattr(self.controller, "detach", None)
        if detach is not None:
            try:
                detach()
            except Exception:  # pragma: no cover - shutdown must not raise
                _LOG.warning("controller detach failed", exc_info=True)
        self.world.stop()


def build_hub_controller(house: str) -> Any:
    """A real hub agent, commissioned off the same survey the world is built from.

    The import is late and local: ``tools/`` is on the simulator's side of the
    fence and ``hub/`` is a separate deliverable that ships to a box in a utility
    cupboard, so the hub package is put on the path here rather than assumed.
    """
    hub_dir = REPO / "hub"
    if str(hub_dir) not in sys.path:
        sys.path.insert(0, str(hub_dir))
    from sim.world.house import load_house
    from veyviz_agent.site import build_agent

    return build_agent(load_house(house), site=house)


#: Set it and the dev hub demands a bearer token, which is what makes the API
#: usable from outside the container. Deliberately not defaulted to anything: a
#: development token baked into a compose file is a development token in the git
#: history, and the one thing worse than no auth is auth everybody already has.
API_TOKEN_ENV = "VEYVIZ_API_TOKEN"


def _serve_hub_api(agent: Any, *, port: int, bind: str = "127.0.0.1") -> Any:
    """Put the hub's local API on a port.

    ``bind`` defaults to loopback, so ``make dev-hub`` on a laptop does not put a
    control API on the coffee-shop WiFi by default. The compose file passes
    ``--bind 0.0.0.0`` because inside a container that is the container's own
    interfaces and the published port is what decides who can reach it.
    ``allow_any_interface`` is then the opt-in ``require_local_bind`` demands;
    on a real hub that same flag is a decision somebody makes about a flat home
    LAN, which is why the API makes you say it out loud rather than defaulting.

    Binding wide is not the same as being reachable. ``ApiModule`` allows
    unauthenticated reads from **loopback only**, and a request that arrives
    through a published Docker port comes from the bridge gateway, not from
    127.0.0.1 -- so without ``VEYVIZ_API_TOKEN`` a curl from the host gets 401,
    correctly. That is printed rather than left to be discovered.
    """
    from veyviz_agent.api import LocalServer

    api = agent.modules.get("api")
    if api is None:  # pragma: no cover - build_agent always registers one
        raise SystemExit("this hub has no api module registered")

    token = os.environ.get(API_TOKEN_ENV, "").strip()
    if token:
        api.token = token
        note = f"bearer token required ({API_TOKEN_ENV} is set)"
    else:
        note = (
            f"no {API_TOKEN_ENV} set: reads are allowed from loopback only, so a "
            "caller outside this process (or outside this container) gets 401"
        )

    server = LocalServer(
        api,
        host=bind,
        port=port,
        allow_any_interface=bind in ("0.0.0.0", "::", "", "*"),
    )
    server.start()
    print(f"hub API on {server.url} -- {note}", flush=True)
    return server


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="dev_stack",
        description="Run the simulated house live, with or without a hub.",
    )
    parser.add_argument(
        "mode",
        choices=("house", "hub"),
        help="house: nothing attached. hub: a real VeyvizAgent attached.",
    )
    parser.add_argument("--house", default="default", help="house file stem")
    parser.add_argument("--tick", type=float, default=DEFAULT_TICK_S)
    parser.add_argument(
        "--speed",
        type=float,
        default=DEFAULT_SPEED,
        help="virtual seconds per real second (default 60; 1 is real time)",
    )
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--port", type=int, default=8123, help="hub API port")
    parser.add_argument(
        "--bind",
        default="127.0.0.1",
        help="hub API bind address. 0.0.0.0 is what a container wants and what a "
        "laptop on a shared network does not (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--report-every",
        type=float,
        default=900.0,
        help="virtual seconds between status lines (default 900, which at the "
        "default --speed 60 is one line every fifteen real seconds)",
    )
    parser.add_argument(
        "--for",
        dest="run_for",
        type=float,
        default=0.0,
        help="stop after this many real seconds (0 = run until interrupted)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s"
    )

    controller = build_hub_controller(args.house) if args.mode == "hub" else None
    live = LiveHouse(
        args.house,
        controller=controller,
        tick=args.tick,
        speed=args.speed,
        seed=args.seed,
    )
    live.start()

    server = None
    if args.mode == "hub":
        server = _serve_hub_api(controller, port=args.port, bind=args.bind)

    def _shutdown(signum: int, _frame: Any) -> None:
        print(f"signal {signum}: stopping", flush=True)
        live.stop()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    try:
        live.run(report_every_s=args.report_every, for_s=args.run_for)
    except KeyboardInterrupt:  # pragma: no cover - interactive
        pass
    if args.run_for > 0:
        print(live.status(), flush=True)
    live.stop()

    if server is not None:
        server.stop()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
