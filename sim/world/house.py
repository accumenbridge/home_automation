"""House configuration: loading, inheritance, deep-merge overrides, validation.

A house file is data, not code, because Phase 2 has to be able to describe a
customer's actual flat without anybody writing Python.  That makes validation
load-bearing: a typo in a room name would otherwise show up as a scenario that
silently asserts nothing.  :func:`validate_house` therefore checks the joins --
every relay channel points at a load that exists, every load sits in a room
that exists, and every adjacency is declared from both sides.

``extends: <stem>`` lets a variant house (the vacant Guardian house) state only
its differences from ``default`` instead of copying seven rooms and eleven
loads, which is the only way the two stay consistent as the model grows.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

import yaml

__all__ = [
    "HOUSES_DIR",
    "HouseConfigError",
    "deep_merge",
    "house_names",
    "house_path",
    "load_house",
    "load_house_file",
    "validate_house",
    "check_house",
    "load_alias_map",
    "KNOWN_DEVICE_TYPES",
    "PARTITION_KINDS",
]

HOUSES_DIR = Path(__file__).resolve().parent / "houses"

#: Mirrors ``sim.devices.DEVICE_TYPES``.  Duplicated as plain strings so that
#: validating a house never drags the whole device layer into the import graph.
KNOWN_DEVICE_TYPES = frozenset({"switch4", "db_module", "presence", "utility", "gate"})

PARTITION_KINDS = frozenset({"solid", "thin", "open"})

_RELAY_KINDS = frozenset({"latching", "non_latching"})
_RESTORE_MODES = frozenset({"sense_actual", "always_off", "restore_last"})

#: Load kinds whose unattended start can injure someone or start a fire.  There
#: is no override for these.  Mirrors ``sim.devices.base.FAIL_OPEN_LOADS`` as
#: plain strings, for the same reason as the device types.
_FAIL_OPEN_KINDS = frozenset({"geyser", "pump", "motor", "barrier"})

#: Load kinds that come up off by default but where resuming is a defensible
#: install choice.  Opting out requires stating a reason in
#: ``allow_restore_on_power``, exactly as ``RelayChannel`` demands.
#: Mirrors ``sim.devices.base.DEFAULT_OFF_LOADS``.
_DEFAULT_OFF_KINDS = _FAIL_OPEN_KINDS | {"ac", "pooja_lamp"}


class HouseConfigError(ValueError):
    """A house file is internally inconsistent or unreadable."""


def _mapping(value: Any) -> Mapping[str, Any]:
    """``value`` if it is a mapping, else an empty one.

    Every cross-reference below reads *another* entry to check it agrees -- the
    far side of an adjacency, the room a metered load sits in.  That entry may
    itself be the malformed one, and the validator's whole job is to return a
    list of problems rather than to raise: a house file with ``adjacent:`` as a
    list would otherwise abort validation with an ``AttributeError`` from deep
    inside a cross-check, hiding both that problem and every other one in the
    file behind a traceback nobody can map back to a line of YAML.
    """
    return value if isinstance(value, Mapping) else {}


# --------------------------------------------------------------------- merging


def deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> Dict[str, Any]:
    """Recursively merge ``override`` onto ``base``, returning a new dict.

    Mappings merge key by key; every other value -- including lists -- replaces
    wholesale.  A list that merged element-wise would make ``bleed_rooms: []``
    unable to mean "no bleed rooms", and a scenario needs to be able to say
    that.
    """
    result: Dict[str, Any] = copy.deepcopy(dict(base))
    for key, value in override.items():
        current = result.get(key)
        if isinstance(current, Mapping) and isinstance(value, Mapping):
            result[key] = deep_merge(current, value)
        else:
            result[key] = copy.deepcopy(value)
    return result


# --------------------------------------------------------------------- loading


def house_path(name: str) -> Path:
    """Path of the house file with stem ``name``."""
    path = HOUSES_DIR / f"{name}.yaml"
    if not path.exists():
        raise HouseConfigError(
            f"no house {name!r} in {HOUSES_DIR}; have {sorted(house_names())}"
        )
    return path


def house_names() -> List[str]:
    """Stems of every shipped house file."""
    return sorted(p.stem for p in HOUSES_DIR.glob("*.yaml"))


def load_house_file(path: Path, *, _seen: Optional[Set[Path]] = None) -> Dict[str, Any]:
    """Read one house file, resolving its ``extends`` chain."""
    path = Path(path).resolve()
    seen = set(_seen or ())
    if path in seen:
        raise HouseConfigError(f"circular house inheritance at {path}")
    seen.add(path)

    with path.open("r", encoding="utf-8") as handle:
        raw = yaml.safe_load(handle)
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise HouseConfigError(f"{path} must contain a mapping, got {type(raw).__name__}")

    raw = _normalise_keys(raw)
    parent = raw.pop("extends", None)
    if parent:
        base = load_house_file(HOUSES_DIR / f"{parent}.yaml", _seen=seen)
        return deep_merge(base, raw)
    return raw


#: YAML 1.1 resolves bare ``on``/``off``/``yes``/``no`` to booleans -- including
#: when they are used as *keys*, which turns ``on: true`` on a load into
#: ``{True: True}``.  Mapping them back is friendlier than demanding every house
#: file quote the word "on".
_BOOL_KEYS = {True: "on", False: "off"}


def _normalise_keys(node: Any) -> Any:
    if isinstance(node, Mapping):
        return {
            _BOOL_KEYS.get(key, key) if isinstance(key, bool) else key: _normalise_keys(value)
            for key, value in node.items()
        }
    if isinstance(node, list):
        return [_normalise_keys(item) for item in node]
    return node


def load_house(
    name: str = "default",
    *,
    overrides: Optional[Mapping[str, Any]] = None,
    validate: bool = True,
) -> Dict[str, Any]:
    """Load a house by stem and deep-merge scenario overrides onto it.

    Args:
        name: file stem under ``sim/world/houses``.
        overrides: the scenario's ``overrides:`` block, merged last.
        validate: raise :class:`HouseConfigError` if the result is inconsistent.
    """
    config = load_house_file(house_path(name))
    config.setdefault("name", name)
    if overrides:
        config = deep_merge(config, overrides)
    if validate:
        check_house(config)
    return config


# ------------------------------------------------------------------ validation


def check_house(config: Mapping[str, Any]) -> None:
    """Raise :class:`HouseConfigError` listing every problem found."""
    problems = validate_house(config)
    if problems:
        name = config.get("name", "<unnamed>")
        joined = "\n  - ".join(problems)
        raise HouseConfigError(f"house {name!r} is inconsistent:\n  - {joined}")


def validate_house(config: Mapping[str, Any]) -> List[str]:
    """Return a list of human-readable consistency problems (empty is good)."""
    problems: List[str] = []
    rooms = config.get("rooms") or {}
    loads = config.get("loads") or {}
    devices = config.get("devices") or {}
    people = config.get("people") or {}
    ac_units = config.get("ac_units") or {}

    if not isinstance(rooms, Mapping) or not rooms:
        return ["'rooms' must be a non-empty mapping"]
    if not isinstance(loads, Mapping):
        return ["'loads' must be a mapping"]

    problems += _check_rooms(rooms)
    problems += _check_loads(loads, rooms)
    problems += _check_ac_units(ac_units, rooms, loads)
    problems += _check_people(people, rooms)
    problems += _check_devices(devices, rooms, loads)
    return problems


def _check_rooms(rooms: Mapping[str, Any]) -> List[str]:
    problems: List[str] = []
    for name, spec in rooms.items():
        spec = spec or {}
        if not isinstance(spec, Mapping):
            problems.append(f"room {name!r} must be a mapping")
            continue
        adjacency = spec.get("adjacent") or {}
        if not isinstance(adjacency, Mapping):
            problems.append(f"room {name!r}: 'adjacent' must be a mapping")
            continue
        for other, partition in adjacency.items():
            if other == name:
                problems.append(f"room {name!r} is declared adjacent to itself")
                continue
            if other not in rooms:
                problems.append(
                    f"room {name!r} is adjacent to unknown room {other!r}"
                )
                continue
            if str(partition) not in PARTITION_KINDS:
                problems.append(
                    f"room {name!r}->{other!r}: partition {partition!r} is not one of "
                    f"{sorted(PARTITION_KINDS)}"
                )
            back = _mapping(_mapping(rooms.get(other)).get("adjacent"))
            if name not in back:
                problems.append(
                    f"adjacency {name!r}->{other!r} is not declared back from {other!r}"
                )
            elif str(back[name]) != str(partition):
                problems.append(
                    f"adjacency {name!r}->{other!r} is {partition!r} but "
                    f"{other!r}->{name!r} is {back[name]!r}"
                )
    return problems


def _check_loads(loads: Mapping[str, Any], rooms: Mapping[str, Any]) -> List[str]:
    problems: List[str] = []
    for name, spec in loads.items():
        spec = spec or {}
        if not isinstance(spec, Mapping):
            problems.append(f"load {name!r} must be a mapping")
            continue
        room = spec.get("room")
        if room is None:
            problems.append(f"load {name!r} names no room")
        elif room not in rooms:
            problems.append(f"load {name!r} is in unknown room {room!r}")
        if not isinstance(spec.get("rated_w", 0.0), (int, float)):
            problems.append(f"load {name!r}: rated_w must be a number")
    return problems


def _check_ac_units(
    ac_units: Mapping[str, Any], rooms: Mapping[str, Any], loads: Mapping[str, Any]
) -> List[str]:
    problems: List[str] = []
    if not isinstance(ac_units, Mapping):
        return ["'ac_units' must be a mapping"]
    for name, spec in ac_units.items():
        spec = _mapping(spec)
        room = spec.get("room")
        load = spec.get("load")
        if room not in rooms:
            problems.append(f"ac unit {name!r} is in unknown room {room!r}")
        if load not in loads:
            problems.append(f"ac unit {name!r} drives unknown load {load!r}")
        elif _mapping(loads[load]).get("room") != room:
            problems.append(
                f"ac unit {name!r} is in room {room!r} but its load {load!r} is in "
                f"{_mapping(loads[load]).get('room')!r}"
            )
    return problems


def _check_people(people: Mapping[str, Any], rooms: Mapping[str, Any]) -> List[str]:
    problems: List[str] = []
    if not isinstance(people, Mapping):
        return ["'people' must be a mapping"]
    for name, spec in people.items():
        spec = _mapping(spec)
        room = spec.get("room")
        if room is not None and room not in rooms:
            problems.append(f"person {name!r} starts in unknown room {room!r}")
    return problems


def _check_devices(
    devices: Mapping[str, Any], rooms: Mapping[str, Any], loads: Mapping[str, Any]
) -> List[str]:
    problems: List[str] = []
    if not isinstance(devices, Mapping):
        return ["'devices' must be a mapping"]
    for name, spec in devices.items():
        spec = spec or {}
        if not isinstance(spec, Mapping):
            problems.append(f"device {name!r} must be a mapping")
            continue
        device_type = spec.get("type")
        if device_type not in KNOWN_DEVICE_TYPES:
            problems.append(
                f"device {name!r} has type {device_type!r}; known types are "
                f"{sorted(KNOWN_DEVICE_TYPES)}"
            )
        room = spec.get("room")
        if room is not None and room not in rooms:
            problems.append(f"device {name!r} is in unknown room {room!r}")

        for key in ("load", "pump_load"):
            load = spec.get(key)
            if load is not None and load not in loads:
                problems.append(f"device {name!r}: {key} {load!r} is not a known load")

        for bleed in spec.get("bleed_rooms") or []:
            if bleed not in rooms:
                problems.append(f"device {name!r}: bleed room {bleed!r} does not exist")
            elif room is not None:
                partition = _mapping(_mapping(rooms.get(room)).get("adjacent")).get(bleed)
                if partition != "thin":
                    problems.append(
                        f"device {name!r}: bleed room {bleed!r} is behind a "
                        f"{partition!r} partition -- radar only bleeds through 'thin'"
                    )

        problems += _check_channels(name, spec.get("channels") or [], loads)
    return problems


def _check_channels(
    device: str, channels: Any, loads: Mapping[str, Any]
) -> List[str]:
    problems: List[str] = []
    if not isinstance(channels, list):
        return [f"device {device!r}: 'channels' must be a list"]
    seen: Set[Any] = set()
    for channel in channels:
        if not isinstance(channel, Mapping):
            problems.append(f"device {device!r}: each channel must be a mapping")
            continue
        index = channel.get("relay")
        if index in seen:
            problems.append(f"device {device!r}: relay {index} is configured twice")
        seen.add(index)
        load = channel.get("load")
        if load is None:
            problems.append(f"device {device!r} relay {index}: no load named")
        elif load not in loads:
            problems.append(
                f"device {device!r} relay {index}: load {load!r} does not exist"
            )
        relay_kind = channel.get("relay_kind", "non_latching")
        restore = channel.get("restore_mode", "always_off")
        if relay_kind not in _RELAY_KINDS:
            problems.append(
                f"device {device!r} relay {index}: relay_kind {relay_kind!r} invalid"
            )
        if restore not in _RESTORE_MODES:
            problems.append(
                f"device {device!r} relay {index}: restore_mode {restore!r} invalid"
            )
        # RelayChannel refuses these at construction; catching them here means a
        # bad house file fails at load time with a readable message instead of
        # deep inside device construction.
        kind = channel.get("load_kind")
        if kind in _FAIL_OPEN_KINDS:
            if relay_kind != "non_latching":
                problems.append(
                    f"device {device!r} relay {index}: a {kind} must be on a "
                    "non_latching (fail-open) relay"
                )
            if restore != "always_off":
                problems.append(
                    f"device {device!r} relay {index}: a {kind} must use "
                    "restore_mode always_off; there is no override for a load "
                    "that can injure or ignite"
                )
            if channel.get("allow_restore_on_power"):
                problems.append(
                    f"device {device!r} relay {index}: a {kind} may never set "
                    "allow_restore_on_power"
                )
        elif kind in _DEFAULT_OFF_KINDS and restore != "always_off":
            if not channel.get("allow_restore_on_power"):
                problems.append(
                    f"device {device!r} relay {index}: a {kind} with "
                    f"restore_mode {restore!r} must state why in "
                    "allow_restore_on_power"
                )
    return problems


# ------------------------------------------------------------------- aliasing


def load_alias_map(config: Mapping[str, Any]) -> Dict[str, Tuple[str, str]]:
    """Map each load name to the ``(device, entity)`` that switches it.

    This is how a scenario gets to say ``entity: geyser`` instead of
    ``entity: db.relay1``.  Loads nothing switches (a fridge on a plug) simply
    do not appear.
    """
    aliases: Dict[str, Tuple[str, str]] = {}
    for device, spec in (config.get("devices") or {}).items():
        spec = spec or {}
        for channel in spec.get("channels") or []:
            load = channel.get("load")
            if load and load not in aliases:
                aliases[load] = (device, f"relay{channel.get('relay')}")
        pump_load = spec.get("pump_load")
        if pump_load and pump_load not in aliases:
            aliases[pump_load] = (device, "pump")
    for name, alias in (config.get("aliases") or {}).items():
        device, _, entity = str(alias).partition(".")
        if entity:
            aliases[name] = (device, entity)
    return aliases
