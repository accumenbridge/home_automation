"""The world model -- physics the devices measure and cannot influence except
through their relays.

Import everything from here; the submodule layout is an implementation detail::

    from sim.world import World, load_house

Nothing in this package imports :mod:`sim.devices` at module scope.  The
dependency runs one way only -- devices know about the world, the world does
not know about devices -- which is what lets a physics test run without a
single piece of firmware in the process.
"""

from sim.world.ac import ACUnit
from sim.world.electrical import Grid, Inverter, Load, LoadProfile, Waveform
from sim.world.house import (
    HOUSES_DIR,
    HouseConfigError,
    check_house,
    deep_merge,
    house_names,
    house_path,
    load_alias_map,
    load_house,
    load_house_file,
    validate_house,
)
from sim.world.occupancy import Occupancy, PartitionKind, Person
from sim.world.thermal import Room, heat_index
from sim.world.water import Tank
from sim.world.weather import Weather
from sim.world.world import Event, World

__all__ = [
    "World",
    "Event",
    "Room",
    "heat_index",
    "Load",
    "LoadProfile",
    "Grid",
    "Inverter",
    "Waveform",
    "Tank",
    "Weather",
    "Person",
    "Occupancy",
    "PartitionKind",
    "ACUnit",
    # house configuration
    "HOUSES_DIR",
    "HouseConfigError",
    "load_house",
    "load_house_file",
    "house_names",
    "house_path",
    "deep_merge",
    "validate_house",
    "check_house",
    "load_alias_map",
]
