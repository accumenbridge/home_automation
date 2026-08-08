"""Assemble one site's hub from the install survey.

Every other module in this package knows how to do one thing well and is
configured by a section of a site config. Nobody, until now, wrote that config
or decided which modules a house gets. This file does both, and it is the only
place in the hub where the answer to "what does *this* house have?" lives.

WHAT A SITE CONFIG IS BUILT FROM
--------------------------------
The **install survey**: the same document that describes the house to the
simulator. Rooms and their depths, what is wired to which relay channel, where
the presence nodes are mounted and how far each one is configured to reach, what
the AC nameplate says, how big the inverter battery is. All of it is static
commissioning data that a person with a tape measure and a screwdriver wrote
down, and none of it is a live reading.

That distinction is the rule this file is written to. A house description also
carries *state* -- ``rooms.living.temperature: 29.0`` is where the simulator's
thermal model starts, and on a real site there is no such number at all. Nothing
here reads one. :func:`site_config` touches names, kinds, geometry and
nameplates; the hub's picture of what the house is *doing* comes over the device
API and from nowhere else, which is what
``test_site_config_reads_no_live_state`` asserts.

WHAT IT DELIBERATELY DOES NOT DERIVE
------------------------------------
**Automations.** :func:`site_config` records what is wired where -- the rule
engine needs that to refuse a rule pointed at a socket -- and instantiates no
rules at all unless the survey says which loads the household asked to have
automated. A hub that arrived and started switching the customer's lights on the
strength of a wiring diagram would be making a decision nobody asked it to make,
and ``slab_crossing_warning`` asserts the consequence directly: a month with the
family at home and not one relay change from the hub.

Turning it on is one line in the survey::

    hub:
      automate: [light_living, fan_living]

which produces exactly the policy-table rules for those loads, refuses the ones
the table forbids, and leaves everything else alone.

**Assurance.** Elderly routine monitoring is a subscribed service with a
heartbeat promise attached. It is registered only when the survey asks for it,
because promising a family that they will hear if monitoring stops -- to a
household that never asked -- is a promise made on their behalf.

**The AC.** ``climate`` refuses a unit with no meter on its circuit, and it is
right to: infrared is one-way, so the circuit meter is the only evidence a
command landed. The reference house's AC is unmetered, so this file configures
no units for it and says so in the log rather than shipping a control loop that
cannot see what it is doing.

TIME
----
Nothing here reads the clock. The agent is handed one -- the simulator's virtual
clock under the harness, a :class:`~veyviz_agent.clock.RealClock` on site -- and
every module below schedules on it.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Mapping, Optional, Tuple

from veyviz_agent.agent import VeyvizAgent
from veyviz_agent.api import ApiModule
from veyviz_agent.assurance import AssuranceModule
from veyviz_agent.climate import ClimateModule
from veyviz_agent.cloud import CloudModule
from veyviz_agent.clock import Clock
from veyviz_agent.energy import EnergyModule
from veyviz_agent.fleet import FleetModule
from veyviz_agent.guardian import GuardianModule
from veyviz_agent.house_state import HouseStateModule
from veyviz_agent.notify import NotifyModule
from veyviz_agent.presence import PresenceModule
from veyviz_agent.rules import (
    LoadKind,
    NEVER_AUTOMATED,
    RuleConfigurationError,
    RuleEngine,
    default_rules,
    load_bindings,
)
from veyviz_agent.store import Store
from veyviz_agent.suggest import SuggestModule
from veyviz_agent.tariff import TariffModule
from veyviz_agent.vitals import VitalsModule

_LOG = logging.getLogger("veyviz.site")

__all__ = [
    "SiteConfigurationError",
    "BEDROOM_HINTS",
    "OUTDOOR_ROOMS",
    "APPLIANCE_CLASSES",
    "STORE_MAINTENANCE_S",
    "site_config",
    "build_agent",
    "StoreKeeper",
]


class SiteConfigurationError(ValueError):
    """A survey this file refuses to commission a hub from.

    Raised while the config is being built, which is before a single timer is
    armed. A survey that names a load kind the policy table has never heard of
    is a survey somebody has to correct, and guessing at it would give a house
    an automation policy nobody wrote.
    """


#: Room-name fragments the survey uses for somewhere people sleep. Sleep
#: detection needs to know which rooms are bedrooms and no sensor can tell it:
#: a bed is not a measurable object. The surveyor names the rooms, so the name
#: is the evidence -- and ``hub.bedrooms`` in the survey overrides this outright
#: for a house whose rooms are called something else.
BEDROOM_HINTS: Tuple[str, ...] = ("bed", "bedroom", "master")

#: Rooms that are outside. A light here is dusk-to-dawn on the solar almanac,
#: never on a lux sensor -- a porch lamp on a photocell lights itself.
OUTDOOR_ROOMS: Tuple[str, ...] = ("outdoor", "outside", "porch", "garden", "compound")

#: Survey load kinds that map onto a ``vitals`` class norm. Anything absent gets
#: no class, which costs the comparison against class norms and keeps the
#: appliance's own history -- an honest degradation rather than a wrong norm.
APPLIANCE_CLASSES: Dict[str, str] = {
    "geyser": "water_heater",
    "ac": "air_conditioner",
    "pump": "pump",
    "fan": "fan",
}

#: How often the store rolls up and prunes. Daily: both operations are about
#: fourteen-day retention, and a hub that ran them hourly would spend a year
#: re-reading the same rows to find nothing.
STORE_MAINTENANCE_S = 86400.0

#: Object ids published by ``firmware/packages/*.yaml``. The hub does not get to
#: choose them -- ESPHome derives them from each entity's ``name:`` -- so they
#: are written out here rather than constructed from a pattern that could drift.
_GRID_VOLTAGE = "grid_voltage"
_GRID_FREQUENCY = "grid_frequency"
_TANK_LEVEL = "tank_level"
_TANK_FULL = "tank_full"
_PUMP_SWITCH = "pump"
_PUMP_RUNNING = "pump_running"
_PUMP_LOCKOUT = "pump_lockout"


# ------------------------------------------------------------------ survey bits


def _mapping(value: Any) -> Dict[str, Any]:
    """``value`` as a plain dict, or an empty one.

    A survey section that is missing and a survey section that is malformed are
    both "nothing to configure from" as far as assembly is concerned; the
    modules below raise on what they cannot use, which is where the error
    belongs.
    """
    return dict(value) if isinstance(value, Mapping) else {}


def _devices_of(house: Mapping[str, Any], device_type: str) -> List[Tuple[str, Dict[str, Any]]]:
    """``(name, spec)`` for every device of one type, in survey order."""
    return [
        (str(name), _mapping(spec))
        for name, spec in _mapping(house.get("devices")).items()
        if str(_mapping(spec).get("type") or "") == device_type
    ]


def _is_bedroom(room: str) -> bool:
    lowered = room.lower()
    return any(hint in lowered for hint in BEDROOM_HINTS)


def _is_outdoor(room: str) -> bool:
    lowered = room.lower()
    return any(hint in lowered for hint in OUTDOOR_ROOMS)


def _load_kind(load: str, survey_kind: Any, room: str) -> LoadKind:
    """The policy-table row this load sits on.

    Args:
        load: the load's name in the survey.
        survey_kind: what the survey called it.
        room: the room it is in.

    Returns:
        The :class:`~veyviz_agent.rules.LoadKind`. A light in an outdoor room is
        an ``OUTDOOR`` load, because "on when it is dark outside" and "on when
        somebody is in the room" are different rules and the survey's word for
        both is "light".

    Raises:
        SiteConfigurationError: on a kind the policy table does not have. A
            silent fallback would hang an automation off a row nobody wrote.
    """
    text = str(survey_kind or "").strip().lower()
    try:
        kind = LoadKind(text)
    except ValueError:
        raise SiteConfigurationError(
            f"load {load!r}: the survey calls it a {survey_kind!r}, which is not "
            f"a row of the policy table; it has "
            f"{sorted(k.value for k in LoadKind)}"
        ) from None
    if kind is LoadKind.LIGHT and _is_outdoor(room):
        return LoadKind.OUTDOOR
    return kind


# ----------------------------------------------------------------- the sections


def _presence_sections(house: Mapping[str, Any]) -> Dict[str, Any]:
    """``presence``, ``presence_sources`` and ``sensors``, from the nodes.

    Each zone's ``cutoff_cm`` is the room's own depth off the survey. A radar
    return measured beyond it is behind a wall by construction -- bed1 is 420 cm
    deep and its node is configured out to 600 cm, which is the whole of
    ``mmwave_neighbour_bleed_through`` -- so the geometry is what refuses it, on
    top of the PIR rule that already did.
    """
    rooms = _mapping(house.get("rooms"))
    zones: Dict[str, Dict[str, Any]] = {}
    sources: Dict[str, str] = {}
    sensors: Dict[str, str] = {}
    for name, spec in _devices_of(house, "presence"):
        room = str(spec.get("room") or "")
        if not room:
            raise SiteConfigurationError(
                f"presence node {name!r}: the survey does not say which room it "
                "is mounted in, and a zone with no room reports occupancy for "
                "nowhere"
            )
        if room in zones:
            raise SiteConfigurationError(
                f"room {room!r} has two presence nodes ({zones[room]['device']} "
                f"and {name}); the house would have two opinions about it and "
                "nothing downstream could reconcile them"
            )
        depth = _mapping(rooms.get(room)).get("depth_cm")
        zone: Dict[str, Any] = {"device": name}
        if depth is not None:
            zone["cutoff_cm"] = float(depth)
        zones[room] = zone
        sources[name] = room
        sensors[room] = name
    return {"presence": {"zones": zones}, "presence_sources": sources, "sensors": sensors}


def _beyond_partition(house: Mapping[str, Any], sensors: Mapping[str, str]) -> Dict[str, str]:
    """``instrumented room -> the uninstrumented room behind its thin partition``.

    A node whose radar reaches past a plasterboard divider is the only sensor
    with any claim on the room next door. Where that room has no node of its
    own, a return the presence stack rejected as beyond its cutoff is evidence
    about *that* room -- which is how an intruder alert can name ``bed2`` in a
    house whose only sensor there is the bed1 radar.
    """
    out: Dict[str, str] = {}
    for room, spec in _mapping(house.get("rooms")).items():
        room = str(room)
        if room not in sensors:
            continue
        for other, partition in _mapping(spec.get("adjacent")).items():
            other = str(other)
            if str(partition) != "thin" or other in sensors or other in out.values():
                continue
            out.setdefault(room, other)
    return out


def _load_section(house: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    """``loads``: what is wired to which channel, and what kind of thing it is.

    Read off the relay channels rather than the ``loads:`` table, because the
    binding the rule engine has to enforce against is the *channel*: the
    dangerous mistake is a rule that says "light" and points at the relay the
    immersion-rod socket is on.
    """
    catalogue = _mapping(house.get("loads"))
    out: Dict[str, Dict[str, Any]] = {}
    for device, spec in _mapping(house.get("devices")).items():
        device = str(device)
        for channel in spec.get("channels") or []:
            channel = _mapping(channel)
            load = str(channel.get("load") or "")
            relay = channel.get("relay")
            if not load or relay is None:
                continue
            entry = _mapping(catalogue.get(load))
            room = str(channel.get("room") or entry.get("room") or spec.get("room") or "")
            kind = _load_kind(load, channel.get("load_kind") or entry.get("kind"), room)
            binding: Dict[str, Any] = {
                "kind": kind.value,
                "target": f"{device}.relay{int(relay)}",
                "room": room,
            }
            # The wall plate's own hold switch. A manual hold means the customer
            # said leave this channel alone, and the engine checks it before
            # every action -- but only a channel behind a wall plate has one. A
            # DB-module contactor has no wall-switch inputs, so naming a
            # `hold<n>` for it would put an entity no node publishes into the
            # commissioned config: the engine reads it as UNAVAILABLE for the
            # life of the install, tools/hardware_mode.py's preflight refuses
            # the switch to real hardware over it, and the reference it names
            # can never be honoured. Where the survey does not say a wall switch
            # is wired, the engine derives the hold from the target instead --
            # and that derivation checks the node's own entity list first, which
            # is the check a hard-coded name skips.
            if channel.get("wall_switch"):
                binding["hold_entity"] = f"{device}.hold{int(relay)}"
            out[load] = binding

    for device, spec in _devices_of(house, "utility"):
        pump = str(spec.get("pump_load") or "")
        if not pump:
            continue
        entry = _mapping(catalogue.get(pump))
        out[pump] = {
            "kind": LoadKind.PUMP.value,
            "target": f"{device}.{_PUMP_SWITCH}",
            "room": str(entry.get("room") or spec.get("room") or ""),
            "level_key": f"{device}.{_TANK_LEVEL}",
        }
    return out


def _db_module(house: Mapping[str, Any]) -> Optional[Tuple[str, Dict[str, Any]]]:
    """The distribution-board node, which is where the incomer is metered."""
    boards = _devices_of(house, "db_module")
    return boards[0] if boards else None


def _tariff_section(house: Mapping[str, Any]) -> Dict[str, Any]:
    """``tariff``: which entity carries the quantity KSEB bills.

    The main incomer's cumulative energy register, and nothing else. A hub with
    no board-level meter gets no ``tariff`` section, and the module is not
    registered: a slab projection off a partial CT would be a confident rupee
    figure computed from the wrong number.
    """
    board = _db_module(house)
    if board is None:
        return {}
    name, spec = board
    if not spec.get("meter_a"):
        return {}
    return {"energy_entity": f"{name}.meter_a_energy"}


def _energy_section(house: Mapping[str, Any], loads: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    """``energy``: the mains-side sense, the incomer, and the shed ranking.

    Circuits are left to be discovered from the devices' own entity lists at
    attach -- that is what a stock install does, and what the survey adds here
    is the one thing discovery cannot infer: which single entity is the
    *mains-side* voltage. Inverter detection is that entity reading ~0 while the
    meters still see load, so naming it wrong would make an outage invisible.
    """
    section: Dict[str, Any] = {}
    board = _db_module(house)
    if board is not None:
        name, _spec = board
        section["main_circuit"] = f"{name}.meter_a"
        section["grid_voltage_entity"] = f"{name}.{_GRID_VOLTAGE}"
        section["grid_frequency_entity"] = f"{name}.{_GRID_FREQUENCY}"

    catalogue = _mapping(house.get("loads"))
    shed: List[Dict[str, Any]] = []
    for load, binding in loads.items():
        entry = _mapping(catalogue.get(load))
        row: Dict[str, Any] = {
            "name": load,
            "kind": str(binding.get("kind") or ""),
            "switch_entity": str(binding.get("target") or ""),
        }
        if entry.get("rated_w") is not None:
            row["rated_w"] = float(entry["rated_w"])
        shed.append(row)
    if shed:
        section["loads"] = shed

    inverter = _mapping(_mapping(house.get("grid")).get("inverter"))
    if inverter.get("battery_wh") is not None:
        # Nameplate off the survey, not a live state of charge. Runtime
        # remaining is computed from the measured draw against this capacity;
        # without it the module reports UNKNOWN, which is the honest answer.
        battery: Dict[str, Any] = {"usable_wh": float(inverter["battery_wh"])}
        if inverter.get("efficiency") is not None:
            battery["efficiency"] = float(inverter["efficiency"])
        if inverter.get("max_output_w") is not None:
            battery["max_output_w"] = float(inverter["max_output_w"])
        section["battery"] = battery
    return section


def _sub_meters(house: Mapping[str, Any]) -> List[Tuple[str, str, str]]:
    """``(device, meter, load)`` for every sub-metered circuit on the board.

    The incomer (``meter_a``) is excluded: it is the whole house, and a whole
    house has no duty cycle to baseline.
    """
    out: List[Tuple[str, str, str]] = []
    board = _db_module(house)
    if board is None:
        return out
    name, spec = board
    for meter in ("meter_b", "meter_c", "meter_d"):
        load = spec.get(meter)
        if load and str(load) != str(spec.get("meter_a") or ""):
            out.append((name, meter, str(load)))
    return out


def _vitals_section(
    house: Mapping[str, Any], sensors: Mapping[str, str]
) -> Dict[str, Any]:
    """``vitals``: the appliances that actually have a meter of their own.

    An appliance with no circuit meter gets no entry, deliberately. There is
    nothing to baseline against, and a health judgement inferred from a
    commanded relay state would be a baseline of the hub's own intentions.
    """
    catalogue = _mapping(house.get("loads"))
    appliances: Dict[str, Dict[str, Any]] = {}
    for device, meter, load in _sub_meters(house):
        entry = _mapping(catalogue.get(load))
        room = str(entry.get("room") or "")
        spec: Dict[str, Any] = {
            "power_entity": f"{device}.{meter}_power",
            "current_entity": f"{device}.{meter}_current",
            "room": room or None,
        }
        node = sensors.get(room)
        if node:
            # The room's own sensor beats the outdoor one: a geyser is fighting
            # the bathroom, not the weather station.
            spec["ambient_entity"] = f"{node}.temperature"
        if entry.get("rated_w") is not None:
            spec["rated_w"] = float(entry["rated_w"])
        appliance_class = APPLIANCE_CLASSES.get(str(entry.get("kind") or "").lower())
        if appliance_class:
            spec["appliance_class"] = appliance_class
        appliances[load] = {k: v for k, v in spec.items() if v is not None}
    return {"appliances": appliances} if appliances else {}


def _climate_section(
    house: Mapping[str, Any], sensors: Mapping[str, str]
) -> Dict[str, Any]:
    """``climate``: only the ACs whose circuit somebody metered.

    Infrared is one-way. The circuit meter is the sole evidence a frame landed,
    so a unit without one cannot be controlled -- only shouted at -- and this
    function leaves it out and logs why rather than configuring a control loop
    that is blind by construction.
    """
    metered = {load: (device, meter) for device, meter, load in _sub_meters(house)}
    units: Dict[str, Dict[str, Any]] = {}
    for name, spec in _mapping(house.get("ac_units")).items():
        name = str(name)
        spec = _mapping(spec)
        room = str(spec.get("room") or "")
        circuit = metered.get(str(spec.get("load") or name))
        if circuit is None:
            _LOG.info(
                "%s is not on a metered circuit, so the hub will not control it: "
                "IR is one-way and the meter is the only proof a command landed",
                name,
            )
            continue
        device, meter = circuit
        unit: Dict[str, Any] = {
            "room": room,
            "power_entity": f"{device}.{meter}_power",
        }
        if spec.get("protocol"):
            unit["protocol"] = str(spec["protocol"])
        node = sensors.get(room)
        if node:
            unit["blaster_device"] = node
            unit["indoor_temperature_entity"] = f"{node}.temperature"
            unit["indoor_humidity_entity"] = f"{node}.humidity"
            unit["remote_entity"] = f"{node}.ir_last_received"
        if spec.get("setpoint_c") is not None:
            unit["default_setpoint_c"] = float(spec["setpoint_c"])
        units[name] = unit
    return {"units": units} if units else {}


def _guardian_section(house: Mapping[str, Any]) -> Dict[str, Any]:
    """``guardian``: the water plant, which is what a vacant house needs watched.

    Deliberately narrow. Occupancy simulation replays the household's own
    pattern onto its own lamps and is an opt-in the survey has to ask for by
    name -- a hub that started lighting rooms in an empty house because it could
    would be doing it to a customer who never agreed. Same for the dry cycles,
    which need an AC the hub can actually verify.
    """
    section: Dict[str, Any] = {}
    for device, spec in _devices_of(house, "utility"):
        if not spec.get("pump_load"):
            continue
        section["pump_entity"] = f"{device}.{_PUMP_SWITCH}"
        section["pump_running_entity"] = f"{device}.{_PUMP_RUNNING}"
        section["pump_lockout_entity"] = f"{device}.{_PUMP_LOCKOUT}"
        section["tank_full_entity"] = f"{device}.{_TANK_FULL}"
        break
    return section


def _house_state_section(
    house: Mapping[str, Any], sensors: Mapping[str, str]
) -> Dict[str, Any]:
    """``house_state``: which rooms are bedrooms, and what is behind a partition.

    ``apertures`` is empty and that is a statement, not an omission: no device
    in the shipped set carries a reed switch, so "a window opened" cannot be
    read off any entity. That absence is exactly why ``house_state`` infers an
    entry from a body count that rose in a house it had observed to be empty,
    and why the alert records ``entry_inferred_from: presence``. Fit contacts
    and they appear here; the rule does not change.
    """
    bedrooms = [
        str(room) for room in _mapping(house.get("rooms")) if _is_bedroom(str(room))
    ]
    return {
        "bedrooms": bedrooms,
        "beyond_partition": _beyond_partition(house, sensors),
    }


# --------------------------------------------------------------- the site config


def site_config(
    house: Mapping[str, Any],
    *,
    site: str = "veyviz",
    overrides: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Translate an install survey into the hub's own configuration.

    Args:
        house: the survey -- rooms, loads, devices, AC units, the inverter's
            nameplate. Live readings in it are ignored; see the module
            docstring.
        site: the site identifier, used in alerts and in anything queued for
            the cloud.
        overrides: sections to merge on top, one level deep. This is where a
            particular install states what the survey cannot: the household's
            rupee threshold, a learned sleep window, which loads they asked to
            have automated.

    Returns:
        A config mapping every module's ``from_config`` understands.

    Raises:
        SiteConfigurationError: on a survey the hub will not commission from --
            a load kind outside the policy table, a presence node with no room,
            two nodes claiming one room.
    """
    presence = _presence_sections(house)
    sensors: Dict[str, str] = presence["sensors"]
    loads = _load_section(house)
    weather = _mapping(house.get("weather"))

    config: Dict[str, Any] = {
        # A mapping rather than a bare name: the outdoor lighting rule needs the
        # site's latitude and longitude, and an astronomical sunset computed at
        # a default that happens to be Kochi would be wrong everywhere else.
        "site": {
            "name": str(site),
            "latitude": weather.get("lat"),
            "longitude": weather.get("lon"),
        },
        "loads": loads,
        "sensors": sensors,
        "presence_sources": presence["presence_sources"],
        "presence": presence["presence"],
        "house_state": _house_state_section(house, sensors),
        "notify": {},
        "rules": {"automate": []},
        "suggest": {},
    }
    if weather.get("lat") is not None:
        config["latitude"] = float(weather["lat"])
    if weather.get("lon") is not None:
        config["longitude"] = float(weather["lon"])

    for key, section in (
        ("tariff", _tariff_section(house)),
        ("energy", _energy_section(house, loads)),
        ("vitals", _vitals_section(house, sensors)),
        ("climate", _climate_section(house, sensors)),
        ("guardian", _guardian_section(house)),
    ):
        if section:
            config[key] = section

    # The survey's own hub block, then the caller's. Both are one level deep on
    # purpose: a section is replaced wholesale rather than half-merged, because
    # a half-merged arming policy is one nobody can read off either document.
    for extra in (_mapping(house.get("hub")), _mapping(overrides)):
        for key, value in extra.items():
            if isinstance(value, Mapping) and isinstance(config.get(key), Mapping):
                merged = dict(config[key])
                merged.update(value)
                config[key] = merged
            else:
                config[key] = value
    return config


# ------------------------------------------------------------------- assembly


class StoreKeeper:
    """Rolls the store up and prunes it, on the injected clock.

    The store ships fourteen-day raw retention with hourly rollups beyond it and
    nothing that calls either. This is that nothing, filled in: without it a hub
    that has run for a year is a hub whose SD card is full of ten-second
    samples, and the failure arrives as a house that stopped working.
    """

    #: Injected by ``agent.register``.
    agent: Any = None

    def __init__(self, *, every_s: float = STORE_MAINTENANCE_S) -> None:
        self.every_s = float(every_s)
        #: ``(rows collapsed, rows pruned)`` totals, for the diagnostics page.
        self.collapsed = 0
        self.pruned = 0
        self._handle: Any = None

    def start(self) -> None:
        if self.agent is None or self.every_s <= 0.0:
            return
        if self._handle is None:
            self._handle = self.agent.every(self.every_s, self.maintain, name="store")

    def stop(self) -> None:
        clock = getattr(self.agent, "clock", None)
        if clock is not None and self._handle is not None:
            clock.cancel(self._handle)
        self._handle = None

    def maintain(self) -> None:
        """One rollup-and-prune pass. Never lets a full disk kill the hub."""
        store = getattr(self.agent, "store", None)
        if store is None or not hasattr(store, "maintain"):
            return
        try:
            collapsed, pruned = store.maintain(self.agent.clock.now)
        except Exception:  # pragma: no cover - housekeeping must not stop a house
            _LOG.exception("store maintenance failed; the hub carries on")
            return
        self.collapsed += int(collapsed)
        self.pruned += int(pruned)

    def snapshot(self) -> Dict[str, Any]:
        return {"collapsed": self.collapsed, "pruned": self.pruned}


def _automation_rules(config: Mapping[str, Any]) -> Tuple[Any, ...]:
    """The rules for the loads the household asked to have automated.

    Args:
        config: the site config, whose ``rules.automate`` names loads from its
            own ``loads`` table.

    Returns:
        Policy-table rules for exactly those loads.

    Raises:
        SiteConfigurationError: if a named load is not in the house, or is one
            the table refuses to automate. Both are configuration errors and
            both are raised here rather than ignored, because an automation that
            silently does nothing looks exactly like one that works.
    """
    wanted = list(_mapping(config.get("rules")).get("automate") or [])
    if not wanted:
        return ()
    bindings = {binding.load: binding for binding in load_bindings(config)}
    chosen = []
    for load in wanted:
        binding = bindings.get(str(load))
        if binding is None:
            raise SiteConfigurationError(
                f"rules.automate names {load!r}, which is not a load in this "
                f"house; it has {sorted(bindings)}"
            )
        if binding.kind in NEVER_AUTOMATED:
            raise SiteConfigurationError(
                f"rules.automate names {load!r}, which this house wires as a "
                f"{binding.kind.value}. The policy table refuses to automate it, "
                "and a survey asking for it is a survey to correct rather than a "
                "request to honour."
            )
        chosen.append(binding)
    return default_rules(chosen)


def build_agent(
    house: Optional[Mapping[str, Any]] = None,
    *,
    config: Optional[Mapping[str, Any]] = None,
    site: str = "veyviz",
    overrides: Optional[Mapping[str, Any]] = None,
    clock: Optional[Clock] = None,
    store: Any = None,
    store_path: Optional[str] = None,
) -> VeyvizAgent:
    """Build a fully wired :class:`~veyviz_agent.agent.VeyvizAgent` for one site.

    The returned agent is registered but not attached: it has no clients, no
    timers and has taken no readings. :meth:`VeyvizAgent.attach` -- which the
    simulator's harness calls, and which a real deployment calls with a client
    per node -- is what starts it.

    Args:
        house: the install survey. Either this or ``config`` must be given.
        config: a ready-made site config, for a caller that has its own.
        site: site identifier, carried on every alert.
        overrides: sections merged over the derived config; see
            :func:`site_config`.
        clock: the clock every module schedules on. ``None`` leaves the agent's
            default, which :meth:`VeyvizAgent.attach` replaces with the
            simulator's virtual clock when there is one.
        store: an open :class:`~veyviz_agent.store.Store`.
        store_path: where to open one, if ``store`` was not given. ``None``
            means in memory, which is right for a test and wrong for a hub.

    Returns:
        The agent, with every module registered on it.

    Raises:
        SiteConfigurationError: on a survey the hub will not commission from.
        ValueError: if neither ``house`` nor ``config`` was given.
    """
    if config is None:
        if house is None:
            raise ValueError(
                "build_agent needs an install survey or a ready-made site config; "
                "a hub assembled from neither would be a hub that knows no house"
            )
        resolved = site_config(house, site=site, overrides=overrides)
    else:
        resolved = dict(config)
        for key, value in _mapping(overrides).items():
            if isinstance(value, Mapping) and isinstance(resolved.get(key), Mapping):
                merged = dict(resolved[key])
                merged.update(value)
                resolved[key] = merged
            else:
                resolved[key] = value

    name = str(_mapping(resolved.get("site")).get("name") or site)

    agent = VeyvizAgent(
        site=name,
        store=store if store is not None else Store(store_path),
        clock=clock,
        config=resolved,
    )

    # The app on the house WiFi is the first place a notification goes, with no
    # internet involved at all, so the local API is the notifier's pusher. A
    # phone that is elsewhere is the cloud's problem and it is allowed to be
    # slow about it; it is not allowed to be in the way.
    api = ApiModule()

    agent.register("notify", NotifyModule.from_config(resolved, pusher=api))
    agent.register("presence", PresenceModule.from_config(resolved))
    agent.register("house_state", HouseStateModule.from_config(resolved))
    try:
        agent.register(
            "rules",
            RuleEngine(
                _automation_rules(resolved), bindings=load_bindings(resolved)
            ),
        )
    except RuleConfigurationError as exc:
        # The engine refuses a rule pointed at a channel the house wires to a
        # socket or a shrine lamp. That is a survey to correct, and it fails
        # here -- at commissioning, with a person looking -- rather than at 2am.
        raise SiteConfigurationError(str(exc)) from exc

    if resolved.get("tariff"):
        agent.register("tariff", TariffModule.from_config(resolved))
    else:
        _LOG.warning(
            "no board-level energy meter in this survey, so no tariff gauge: a "
            "slab projection off a partial CT would be a confident rupee figure "
            "computed from the wrong number"
        )
    agent.register("energy", EnergyModule.from_config(resolved))
    agent.register("climate", ClimateModule.from_config(resolved))
    agent.register("vitals", VitalsModule.from_config(resolved))
    agent.register("guardian", GuardianModule.from_config(resolved, site_seed=name))
    agent.register("suggest", SuggestModule.from_config(resolved))
    if resolved.get("assurance"):
        # Only when the household asked for it. See the module docstring.
        agent.register("assurance", AssuranceModule.from_config(resolved))
    agent.register("api", api)
    # No transport and no worker thread: a site with no cloud configured still
    # queues, bounded, so the backlog goes out the moment one is set and nothing
    # was silently discarded meanwhile. The deployment injects the transport.
    agent.register("cloud", CloudModule(transport=None, worker=False))
    agent.register("fleet", FleetModule(uploader=None, worker=False))
    agent.register("store_keeper", StoreKeeper())
    return agent
