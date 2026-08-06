"""Virtual ESPHome nodes.

Each class mirrors one physical Veyviz product and exposes an identical native
API entity set, so the hub cannot tell simulated hardware from real hardware.
"""

from sim.devices.base import (
    HEATING_LOADS,
    LoadKind,
    RelayChannel,
    RelayKind,
    RestoreMode,
    UnsafeChannelConfig,
    VirtualDevice,
    WallSwitchInput,
)
from sim.devices.db_module import VirtualDBModule
from sim.devices.gate_node import VirtualGateNode
from sim.devices.metering import BL0940
from sim.devices.presence_node import VirtualPresenceNode
from sim.devices.switch_module import VirtualSwitchModule
from sim.devices.utility_node import VirtualUtilityNode

#: Device type string -> class, used by the harness to build a house.
DEVICE_TYPES = {
    "switch4": VirtualSwitchModule,
    "db_module": VirtualDBModule,
    "presence": VirtualPresenceNode,
    "utility": VirtualUtilityNode,
    "gate": VirtualGateNode,
}

__all__ = [
    "VirtualDevice",
    "RelayChannel",
    "RelayKind",
    "RestoreMode",
    "LoadKind",
    "HEATING_LOADS",
    "WallSwitchInput",
    "UnsafeChannelConfig",
    "BL0940",
    "VirtualSwitchModule",
    "VirtualDBModule",
    "VirtualPresenceNode",
    "VirtualUtilityNode",
    "VirtualGateNode",
    "DEVICE_TYPES",
]
