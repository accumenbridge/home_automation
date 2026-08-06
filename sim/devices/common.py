"""Fragments every virtual device needs, written once.

Four device modules were written in parallel against the same frozen base class
and each of them independently grew the same three pieces of boilerplate: the
ESPHome object_id derivation check, the "sample at the world's physics tick"
resolution, and -- on the two boards that carry relays -- the channel-config
parsing.  Three copies of a safety check is two copies too many: the next
person to tighten one of them has no way of knowing the other two exist, and a
divergence there is silent, because each copy passes its own module's tests.

Nothing here makes a decision about the house.  It is name derivation, config
parsing and object construction, which is exactly the material that is
identical across device types and must stay that way.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from sim.devices.base import (
    LoadKind,
    RelayChannel,
    RelayKind,
    RestoreMode,
)
from sim.esphome_api import (
    APIServer,
    Entity,
    EntityKind,
    EntityNamingError,
    esphome_object_id,
)

__all__ = [
    "frozen_name",
    "add_sensor",
    "add_binary_sensor",
    "add_text_sensor",
    "add_switch",
    "resolve_tick_period",
    "channel_specs",
    "load_kind_for",
    "build_relay_channel",
]


def frozen_name(object_id: str, name: str) -> str:
    """Return ``name``, having checked ESPHome would derive ``object_id`` from it.

    ESPHome has no ``object_id:`` key: the wire identity is sanitised out of the
    entity's friendly name.  A rename therefore *moves* an entity in real
    firmware, silently, and Phase 2 diffs the compiled entity list against
    :meth:`~sim.devices.base.VirtualDevice.entity_manifest`.  Checking the
    derivation at construction means the simulator notices first.

    Args:
        object_id: the frozen wire identity this entity must keep.
        name: the friendly name to publish.

    Returns:
        ``name`` unchanged, so this reads inline at the call site.

    Raises:
        EntityNamingError: if the name would not sanitise back to ``object_id``.
    """
    derived = esphome_object_id(name)
    if derived != object_id:
        raise EntityNamingError(
            f"entity name {name!r} yields object_id {derived!r}, but the "
            f"frozen object_id is {object_id!r}"
        )
    return name


def add_sensor(api: APIServer, object_id: str, name: str, **kwargs: Any) -> Entity:
    """Register a numeric sensor whose name derives back to ``object_id``.

    ``state_class`` defaults to ``"measurement"``, which is what every sensor in
    this product is except the two daily counters that reset at midnight and
    therefore pass ``total_increasing`` explicitly.
    """
    kwargs.setdefault("state_class", "measurement")
    return api.add(object_id, frozen_name(object_id, name), EntityKind.SENSOR, **kwargs)


def add_binary_sensor(
    api: APIServer, object_id: str, name: str, device_class: Optional[str] = None, **kwargs: Any
) -> Entity:
    """Register a binary sensor whose name derives back to ``object_id``.

    ``device_class`` is a rendering hint for the dashboard and carries no logic:
    it picks an icon pair, it does not make a claim about the room.
    """
    return api.add(
        object_id,
        frozen_name(object_id, name),
        EntityKind.BINARY_SENSOR,
        device_class=device_class,
        **kwargs,
    )


def add_text_sensor(api: APIServer, object_id: str, name: str, **kwargs: Any) -> Entity:
    """Register a text sensor whose name derives back to ``object_id``."""
    return api.add(
        object_id, frozen_name(object_id, name), EntityKind.TEXT_SENSOR, **kwargs
    )


def add_switch(api: APIServer, object_id: str, name: str, **kwargs: Any) -> Entity:
    """Register a switch whose name derives back to ``object_id``.

    ``assumed_state`` defaults to ``False``: nothing in this product reports a
    state it did not read, so an assumed state would be a claim no device here
    is entitled to make.
    """
    kwargs.setdefault("assumed_state", False)
    return api.add(object_id, frozen_name(object_id, name), EntityKind.SWITCH, **kwargs)


def resolve_tick_period(device: Any) -> float:
    """Sampling period for ``device``: its config, else the world's physics tick.

    Following the world matters more than it looks.  A node sampling once a
    second while the world integrates in 300 s steps re-reads identical physics
    three hundred times and buries the event queue under callbacks that cannot
    observe anything new -- which is the difference between the eight-week
    fridge scenario finishing in seconds and finishing in minutes.
    """
    return float(
        device.config.get("tick_period")
        or getattr(device.world, "tick_s", 0.0)
        or device.tick_period
    )


def channel_specs(device: Any) -> Dict[int, Mapping[str, Any]]:
    """Channel config keyed by relay index, rejecting a duplicated index.

    Two entries claiming the same relay is a house-file bug where the second
    silently wins, and the loser is a configured load with nothing driving it --
    which reads downstream as "the geyser never came on" rather than as a typo.
    """
    specs: Dict[int, Mapping[str, Any]] = {}
    for entry in device.config.get("channels") or []:
        index = int(entry.get("relay", len(specs) + 1))
        if index in specs:
            raise ValueError(f"{device.name}: relay {index} is configured twice")
        specs[index] = entry
    return specs


def load_kind_for(device: Any, spec: Mapping[str, Any], load: Optional[str]) -> LoadKind:
    """Kind of load on a channel: stated in the channel, else read off the world.

    Reading it off the world is what makes ``load: geyser`` enough to get a
    fail-open contactor without the house file having to say so twice -- and two
    places to state the same safety-relevant fact is two places for them to
    disagree.
    """
    stated = spec.get("load_kind")
    if stated:
        return LoadKind(stated)
    if load and device.world is not None:
        try:
            return LoadKind(device.world.load(load).kind)
        except (KeyError, ValueError):
            pass
    return LoadKind.OTHER


def build_relay_channel(
    device: Any,
    index: int,
    spec: Mapping[str, Any],
    *,
    default_relay_kind: Optional[RelayKind] = None,
) -> RelayChannel:
    """Build one relay channel from its house-file entry.

    Args:
        device: the node the channel belongs to; used for its world and name.
        index: relay index, 1-based, which fixes the frozen object_id.
        spec: the channel's mapping from the house file.
        default_relay_kind: relay fitted when the channel does not state one.
            ``None`` means fail-open, which is the right default for anything
            whose wiring is not known to be bistable.

    Returns:
        A validated :class:`~sim.devices.base.RelayChannel`.  Validation is the
        channel's own job and it raises on an unsafe combination -- this only
        assembles the arguments.
    """
    load = spec.get("load")
    relay_kind = (
        RelayKind(spec["relay_kind"])
        if spec.get("relay_kind")
        else (default_relay_kind or RelayKind.NON_LATCHING)
    )
    restore_mode: Optional[RestoreMode] = (
        RestoreMode(spec["restore_mode"]) if spec.get("restore_mode") else None
    )
    return RelayChannel(
        index=index,
        object_id=f"relay{index}",
        # ESPHome sanitises the object_id out of the name, so the name has to be
        # the one that sanitises back to the frozen object_id.
        name=frozen_name(f"relay{index}", f"Relay{index}"),
        load=load,
        load_kind=load_kind_for(device, spec, load),
        relay_kind=relay_kind,
        restore_mode=restore_mode,
        allow_restore_on_power=spec.get("allow_restore_on_power"),
    )
