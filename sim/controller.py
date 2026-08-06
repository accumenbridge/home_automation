"""The seam between the simulator and whatever is controlling the house.

Phase 1 deliberately ships no controller.  Devices must be autonomous for the
behaviours that matter -- the wall-switch reflex, the pump interlocks, the
post-outage relay policy -- and the only honest way to prove that is to run
those scenarios with *nothing* attached.

Phase 3's ``veyviz_agent`` implements :class:`Controller` and gets attached by
the harness when a scenario asks for it.  Until then, scenarios that assert hub
*policy* (house state, tariff projection, notification caps) declare
``requires: [hub]`` and the runner reports them as PENDING rather than quietly
passing on a stub -- a stub controller would be a second source of truth for
rules that must live in exactly one place.
"""

from __future__ import annotations

from typing import Any, Dict, List, Protocol, runtime_checkable

__all__ = ["Controller", "NullController", "CapturedAlert"]


class CapturedAlert(dict):
    """An alert a controller raised, recorded for scenario assertions."""


@runtime_checkable
class Controller(Protocol):
    """What the harness needs from a controller.

    Implementations get the world and a live :class:`~sim.esphome_api.APIClient`
    per device -- the same objects the real agent will hold, because the real
    agent connects over the same native API.
    """

    name: str

    def attach(self, world: Any, clients: Dict[str, Any]) -> None:
        """Connect to the devices and start whatever periodic work is needed."""

    def detach(self) -> None:
        """Stop cleanly.  Must leave the devices running."""

    def alerts(self) -> List[CapturedAlert]:
        """Alerts raised so far, oldest first."""


class NullController:
    """No controller at all.

    Attaching this is a positive statement, not a placeholder: it says the
    scenario's expected behaviour comes entirely from the devices themselves.
    ``hub_offline_wall_switch_still_works`` runs under it by definition.
    """

    name = "null"

    def attach(self, world: Any, clients: Dict[str, Any]) -> None:
        return None

    def detach(self) -> None:
        return None

    def alerts(self) -> List[CapturedAlert]:
        return []
