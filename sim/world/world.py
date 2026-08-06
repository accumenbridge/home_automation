"""The world: one object holding every physical fact the devices measure.

A device never computes anything about the house.  It reads the world, applies
its own sensor's limits to what it read, and publishes.  The split matters:
when a scenario asserts that a tank level sensor goes ``UNAVAILABLE``, the tank
still has water in it -- the *sensor* is out of its range, and the world is what
proves the two are different statements.

Everything is driven from a single physics tick registered on the virtual
clock.  One tick, one ordering, no hidden coupling between subsystems:

1. air conditioners decide whether their compressors are running,
2. loads advance their own state and work out what they are drawing,
3. the grid takes the new house load and the inverter drains against it,
4. the tank moves water,
5. rooms integrate their air against outdoor conditions and internal heat.
"""

from __future__ import annotations

import inspect
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, List, Mapping, Optional

from sim.clock import VirtualClock
from sim.world.ac import ACUnit
from sim.world.electrical import Grid, Inverter, Load, LoadProfile, Waveform
from sim.world.house import load_house
from sim.world.occupancy import Occupancy, Person
from sim.world.thermal import Room
from sim.world.water import Tank
from sim.world.weather import Weather

__all__ = ["World", "Event"]

#: Default physics tick when a config does not state one.
DEFAULT_TICK_S = 1.0


@dataclass(frozen=True)
class Event:
    """Something that happened, timestamped in virtual time.

    The event log is what turns a failed assertion into a story: the runner
    prints the last fifteen of these next to the failure so the reader can see
    what the house was doing at the time.
    """

    kind: str
    at: datetime
    fields: Dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:  # pragma: no cover - formatting aid
        detail = " ".join(f"{k}={v!r}" for k, v in self.fields.items())
        return f"{self.at:%Y-%m-%d %H:%M:%S} {self.kind} {detail}".rstrip()


class World:
    """Physical state of one house, advanced by one clock.

    Args:
        clock: the simulation clock.  Nothing here reads any other time source.
        config: a house config dict (see :mod:`sim.world.house`).
        seed: seed for the world RNG.  Everything stochastic -- body placement,
            sensor jitter a device may ask for -- draws from :attr:`rng`, so a
            seed fully determines a run.
    """

    def __init__(
        self,
        clock: VirtualClock,
        config: Optional[Mapping[str, Any]] = None,
        *,
        seed: int = 0,
    ) -> None:
        self.clock = clock
        self.seed = int(seed)
        self.rng = random.Random(self.seed)
        self.config: Dict[str, Any] = dict(config or {})
        self.events: List[Event] = []
        self.devices: Dict[str, Any] = {}

        self.tick_s = float(self.config.get("tick", DEFAULT_TICK_S) or DEFAULT_TICK_S)

        self.weather = self._build_weather()
        self.rooms = self._build_rooms()
        self.loads = self._build_loads()
        self.ac_units = self._build_ac_units()
        self.grid = self._build_grid()
        for load in self.loads.values():
            load._grid = self.grid
        self.tank = self._build_tank()
        self._pump_load = self._find_pump_load()
        self.occupancy = self._build_occupancy()
        #: Same object as ``occupancy.people``; the contract names both.
        self.people = self.occupancy.people

        self._tick_handle: Any = None
        self._last_tick_s = self.clock.monotonic()
        self._total_w = 0.0

    @classmethod
    def from_config(
        cls,
        config: Mapping[str, Any],
        clock: VirtualClock,
        *,
        seed: int = 0,
    ) -> "World":
        """Build a world from a house config dict."""
        return cls(clock, config, seed=seed)

    @classmethod
    def from_house(
        cls,
        name: str,
        clock: VirtualClock,
        *,
        seed: int = 0,
        overrides: Optional[Mapping[str, Any]] = None,
    ) -> "World":
        """Build a world from a shipped house file plus scenario overrides."""
        return cls(clock, load_house(name, overrides=overrides), seed=seed)

    # ------------------------------------------------------------- assembly

    def _build_weather(self) -> Weather:
        spec = dict(self.config.get("weather") or {})
        pinned = {
            key: spec.pop(key)
            for key in ("temperature", "humidity")
            if key in spec and spec[key] is not None
        }
        weather = Weather(clock=self.clock, **spec)
        if pinned:
            weather.override(**pinned)
        return weather

    def _build_rooms(self) -> Dict[str, Room]:
        rooms: Dict[str, Room] = {}
        for name, spec in (self.config.get("rooms") or {}).items():
            room = Room(name=name, **dict(spec or {}))
            room._world = self
            rooms[name] = room
        return rooms

    def _build_loads(self) -> Dict[str, Load]:
        loads: Dict[str, Load] = {}
        for name, spec in (self.config.get("loads") or {}).items():
            spec = dict(spec or {})
            spec.setdefault("room", "living")
            if "profile" in spec:
                spec["profile"] = LoadProfile(spec["profile"])
            for key in ("duty_low", "duty_high"):
                if key in spec and spec[key] is not None:
                    spec[key] = tuple(spec[key])
            loads[name] = Load(name=name, **spec)
        return loads

    def _build_ac_units(self) -> Dict[str, ACUnit]:
        units: Dict[str, ACUnit] = {}
        for name, spec in (self.config.get("ac_units") or {}).items():
            spec = dict(spec or {})
            load_name = spec.pop("load")
            unit = ACUnit(name=name, load=self.loads[load_name], **spec)
            unit._log = self.log_event
            units[name] = unit
        return units

    def _build_grid(self) -> Grid:
        spec = dict(self.config.get("grid") or {})
        inverter_spec = spec.pop("inverter", None)
        inverter: Optional[Inverter] = None
        if inverter_spec:
            inverter_spec = dict(inverter_spec)
            if "waveform" in inverter_spec:
                inverter_spec["waveform"] = Waveform(inverter_spec["waveform"])
            inverter = Inverter(**inverter_spec)
            inverter._log = self.log_event
        grid = Grid(inverter=inverter, **spec)
        grid._log = self.log_event
        return grid

    def _build_tank(self) -> Tank:
        return Tank(**dict(self.config.get("tank") or {}))

    def _find_pump_load(self) -> Optional[Load]:
        """The load whose motor lifts water into the tank, if there is one."""
        for spec in (self.config.get("devices") or {}).values():
            name = (spec or {}).get("pump_load")
            if name in self.loads:
                return self.loads[name]
        for load in self.loads.values():
            if load.kind == "pump":
                return load
        return None

    def _sync_pump(self) -> None:
        """Keep the tank's contactor state equal to the pump motor's state.

        An energised pump motor *is* a running pump, so the two cannot be
        allowed to disagree.  Note what this does not do: it never refuses a
        command.  The utility node's dry-run and overflow interlocks decide
        whether the motor is energised at all, and they can only be shown to
        work if the world would otherwise have obeyed.
        """
        if self._pump_load is not None:
            self.tank.pump_running = self._pump_load.active

    def _build_occupancy(self) -> Occupancy:
        occupancy = Occupancy(self.clock, self.rooms, rng=self.rng)
        for name, spec in (self.config.get("people") or {}).items():
            spec = dict(spec or {})
            occupancy.add(Person(name=name, **spec))
        return occupancy

    # ------------------------------------------------------------- lifecycle

    def start(self) -> None:
        """Register the physics tick on the clock.

        One timer runs the entire world.  Devices register their own ticks
        separately, which is exactly the real relationship: the house does not
        wait for firmware.
        """
        if self._tick_handle is not None:
            self.clock.cancel(self._tick_handle)
        self._last_tick_s = self.clock.monotonic()
        self._tick_handle = self.clock.every(self.tick_s, self._tick, name="world")

    def stop(self) -> None:
        if self._tick_handle is not None:
            self.clock.cancel(self._tick_handle)
            self._tick_handle = None

    def register_device(self, device: Any) -> Any:
        """Attach a virtual device.  The world never calls back into it."""
        self.devices[device.name] = device
        return device

    def device(self, name: str) -> Any:
        try:
            return self.devices[name]
        except KeyError:
            raise KeyError(
                f"no device {name!r}; have {sorted(self.devices)}"
            ) from None

    # ------------------------------------------------------------- accessors

    def load(self, name: str) -> Load:
        try:
            return self.loads[name]
        except KeyError:
            raise KeyError(f"no load {name!r}; have {sorted(self.loads)}") from None

    def room(self, name: str) -> Room:
        try:
            return self.rooms[name]
        except KeyError:
            raise KeyError(f"no room {name!r}; have {sorted(self.rooms)}") from None

    def person(self, name: str) -> Person:
        return self.occupancy.person(name)

    def ac(self, name: str) -> ACUnit:
        try:
            return self.ac_units[name]
        except KeyError:
            raise KeyError(
                f"no ac unit {name!r}; have {sorted(self.ac_units)}"
            ) from None

    def ac_in(self, room: str) -> Optional[ACUnit]:
        """The AC unit serving ``room``, if there is one."""
        for unit in self.ac_units.values():
            if unit.room == room:
                return unit
        return None

    def loads_in(self, room: str) -> List[Load]:
        return [load for load in self.loads.values() if load.room == room]

    def set_load(self, name: str, on: bool) -> None:
        """Energise or de-energise a load.  Called by relay channels."""
        self.load(name).mark_switched(bool(on))
        self._sync_pump()

    def total_power_w(self) -> float:
        """Instantaneous demand of the whole house, watts."""
        return sum(load.power_w for load in self.loads.values())

    def total_energy_wh(self) -> float:
        return sum(load.energy_wh for load in self.loads.values())

    # ----------------------------------------------------------------- events

    def log_event(self, kind: str, **fields: Any) -> None:
        """Record something worth reading back after a failure."""
        self.events.append(Event(kind=kind, at=self.clock.now, fields=dict(fields)))

    def events_of(self, kind: str) -> List[Event]:
        """Every event of one kind, oldest first."""
        return [event for event in self.events if event.kind == kind]

    def recent_events(self, count: int = 15) -> List[Event]:
        return self.events[-count:]

    # --------------------------------------------------------------- controls

    def power_outage(self) -> None:
        self.grid.outage()

    def power_restore(self) -> None:
        self.grid.restore()

    def inverter_on(self) -> None:
        if self.grid.inverter is None:
            raise RuntimeError("this house has no inverter")
        self.grid.inverter.turn_on()
        self.log_event("inverter.on", soc=round(self.grid.inverter.soc, 4))

    def inverter_off(self) -> None:
        if self.grid.inverter is None:
            raise RuntimeError("this house has no inverter")
        self.grid.inverter.turn_off()
        self.log_event("inverter.off", soc=round(self.grid.inverter.soc, 4))

    def open_window(self, which: str, open_: bool = True) -> None:
        """Open (or close) a window, by room name or declared aperture name."""
        for room in self._rooms_for_aperture(which, "windows"):
            room.windows_open = bool(open_)
        self.log_event("window.open" if open_ else "window.close", which=which)

    def open_door(self, which: str, open_: bool = True) -> None:
        """Open (or close) a door, by room name or declared aperture name."""
        for room in self._rooms_for_aperture(which, "doors"):
            room.doors_open = bool(open_)
        self.log_event("door.open" if open_ else "door.close", which=which)

    def _rooms_for_aperture(self, which: str, key: str) -> List[Room]:
        if which in self.rooms:
            return [self.rooms[which]]
        matched: List[Room] = [
            room for room in self.rooms.values() if which in getattr(room, key)
        ]
        if not matched:
            raise KeyError(
                f"no {key[:-1]} or room named {which!r}; rooms are {sorted(self.rooms)}"
            )
        return matched

    # ------------------------------------------------------------------ ticks

    def _tick(self) -> None:
        now = self.clock.monotonic()
        dt = now - self._last_tick_s
        if dt <= 0.0:
            return
        self._last_tick_s = now
        self._integrate(dt)

    def integrate_now(self) -> None:
        """Integrate the partial interval since the last tick, right now.

        The harness calls this immediately before evaluating an assertion so
        that a check at 08:00:01 sees the house as it is at 08:00:01 rather
        than as it was at the last whole tick.
        """
        self._tick()

    def _integrate(self, dt: float) -> None:
        # Outdoor conditions are sampled at the midpoint of the step.  Midpoint
        # sampling is second-order accurate, which is what keeps a 300 s tick
        # agreeing with a 1 s tick while the sun is moving.
        midpoint = self.clock.now - timedelta(seconds=dt / 2.0)
        outdoor_c = self.weather.temperature_at(midpoint)
        outdoor_rh = self.weather.humidity_at(midpoint)

        for unit in self.ac_units.values():
            room = self.rooms.get(unit.room)
            unit.step(dt, room.temperature if room is not None else outdoor_c)

        for load in self.loads.values():
            room = self.rooms.get(load.room)
            ambient = room.temperature if room is not None else outdoor_c
            load.step_state(dt, ambient)

        total_w = sum(load.power_w for load in self.loads.values())
        self.grid.step(dt, total_w)
        for load in self.loads.values():
            load.step_energy(dt)
        self._total_w = total_w

        self._sync_pump()
        self.tank.step(dt)

        for room in self.rooms.values():
            unit = self.ac_in(room.name)
            cooling = room.k_cool if (unit is not None and unit.cooling_active) else 0.0
            rate, floor = unit.dehumidification() if unit is not None else (0.0, 100.0)
            internal_w = sum(load.heat_w for load in self.loads.values() if load.room == room.name)
            room.step(
                dt,
                outdoor_c=outdoor_c,
                outdoor_rh=outdoor_rh,
                cooling=cooling,
                dehumidify_rate=rate,
                dehumidify_floor=floor,
                internal_w=internal_w,
            )

    # -------------------------------------------------------------- resolving

    def resolve(self, path: str) -> Any:
        """Read a dotted path into the world, e.g. ``rooms.bed1.temperature``.

        A callable at the end of a path is invoked only if it needs no
        arguments, so ``total_power_w`` reads as a value while
        ``loads.fridge.duty_cycle_window`` comes back as something the caller
        can still parameterise.
        """
        node: Any = self
        walked: List[str] = []
        for part in path.split("."):
            walked.append(part)
            try:
                if isinstance(node, Mapping):
                    node = node[part]
                else:
                    node = getattr(node, part)
            except (KeyError, AttributeError):
                raise KeyError(
                    f"world path {path!r} has nothing at {'.'.join(walked)!r}"
                ) from None
        if callable(node) and _takes_no_arguments(node):
            node = node()
        return node

    def snapshot(self) -> Dict[str, Any]:
        """A flat picture of the house, for debugging a failing scenario."""
        return {
            "at": self.clock.now.isoformat(),
            "outdoor_c": round(self.weather.temperature, 2),
            "outdoor_rh": round(self.weather.humidity, 1),
            "outdoor_lux": round(self.weather.outdoor_lux, 0),
            "supply": self.grid.supply_present,
            "waveform": self.grid.waveform.value,
            "voltage": round(self.grid.voltage, 1),
            "power_w": round(self.total_power_w(), 1),
            "tank_pct": round(self.tank.level_pct, 1),
            "rooms": {
                name: {
                    "temperature": round(room.temperature, 2),
                    "humidity": round(room.humidity, 1),
                }
                for name, room in self.rooms.items()
            },
            "people": {p.name: p.room for p in self.people.values()},
        }

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<World {self.config.get('name', 'house')!r} at {self.clock.now:%H:%M:%S} "
            f"{self.total_power_w():.0f}W>"
        )


def _takes_no_arguments(target: Any) -> bool:
    try:
        signature = inspect.signature(target)
    except (TypeError, ValueError):  # pragma: no cover - builtins
        return False
    return all(
        parameter.default is not inspect.Parameter.empty
        or parameter.kind
        in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        for parameter in signature.parameters.values()
    )
