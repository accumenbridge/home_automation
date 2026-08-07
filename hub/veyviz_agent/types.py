"""Shared vocabulary for the hub agent.

Every module below this one speaks in these types. They are deliberately small
and deliberately not imported from ``sim`` -- the hub runs against real hardware
too, and a hub that imported the simulator would be a hub that could not ship.
``tests/test_architecture.py`` asserts that separation rather than trusting it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, Optional

__all__ = [
    "AlertTier",
    "Alert",
    "RoomState",
    "HouseMode",
    "Confidence",
    "Reading",
    "Proposal",
    "ActuationDenied",
]


class ActuationDenied(RuntimeError):
    """Raised when a module without actuation rights tries to switch something.

    The LLM module is the reason this exists. A model that can phrase a report
    is a model that can be argued into switching a geyser, so the boundary is
    enforced by the type system and by a test that inspects the module's
    imports -- not by a comment asking nicely.
    """


class AlertTier(str, Enum):
    """What an alert is allowed to interrupt.

    The tiers exist because an alerting system nobody trusts is an alerting
    system nobody reads, and the fastest way there is to push a customer three
    notifications a week about their fridge.
    """

    #: Immediate, uncapped, pushed. Leak, smoke, a promise that has stopped
    #: being kept. If it is not worth waking someone at 3am, it is not SAFETY.
    SAFETY = "safety"
    #: Money. Rolled into the monthly report and never pushed on its own.
    FINANCIAL = "financial"
    #: In-app log only. Never pushed, at any volume, for any reason.
    INFORMATIONAL = "informational"


@dataclass
class Alert:
    """Something the hub wants a person to know.

    Carries ``type`` rather than ``kind`` because the scenario runner matches on
    it, and a mismatch there would silently make every alert assertion vacuous.
    """

    type: str
    tier: AlertTier
    message: str
    at: Optional[datetime] = None
    site: Optional[str] = None
    room: Optional[str] = None
    #: Rupees, where the alert is about money. Never a kWh figure: customers
    #: reason in rupees and the translation is ours to do, not theirs.
    rupees: Optional[float] = None
    detail: Dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "type": self.type,
            "tier": self.tier.value,
            "message": self.message,
        }
        if self.at is not None:
            out["at"] = self.at
        for key in ("site", "room", "rupees"):
            value = getattr(self, key)
            if value is not None:
                out[key] = value
        out.update(self.detail)
        return out


class RoomState(str, Enum):
    """Occupancy state machine for one room.

    ``TRANSIENT`` is the whole point. Somebody crossing the living room to reach
    the kitchen is not an occupant, and treating them as one is how a fan comes
    on for a four-second walk-through. Only a dwell timer promotes them.
    """

    EMPTY = "empty"
    TRANSIENT = "transient"
    OCCUPIED = "occupied"
    #: Recently vacated. Holds the lights on for a moment, because a radar that
    #: briefly loses a still person must not drop the room in the dark.
    GRACE = "grace"


class HouseMode(str, Enum):
    """What the house believes is happening, which decides what may alert."""

    HOME_AWAKE = "home_awake"
    #: Perimeter armed, interior COMPLETELY ignored. A person walking to their
    #: own bathroom at 2am must never trip anything.
    HOME_ASLEEP = "home_asleep"
    AWAY = "away"
    VACANT = "vacant"


class Confidence(str, Enum):
    """How much a number should be trusted when it is shown to a customer."""

    #: Measured, in-domain, trustworthy.
    MEASURED = "measured"
    #: Derived from a measurement that is valid, but through an assumption --
    #: current-only estimation at an assumed 230 V during an inverter outage.
    #: Anything ESTIMATED must be labelled as such wherever it is displayed.
    ESTIMATED = "estimated"
    #: Not known. Never rendered as a number.
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Reading:
    """One sensor value and how much it can be trusted.

    Pairing the value with its confidence at the type level is what stops an
    estimated figure being averaged into a bill and displayed as measured.
    """

    value: Optional[float]
    confidence: Confidence = Confidence.MEASURED
    at: Optional[datetime] = None
    unit: Optional[str] = None

    @property
    def known(self) -> bool:
        return self.value is not None and self.confidence is not Confidence.UNKNOWN

    @classmethod
    def unknown(cls, *, at: Optional[datetime] = None) -> "Reading":
        return cls(value=None, confidence=Confidence.UNKNOWN, at=at)


@dataclass(frozen=True)
class Proposal:
    """A suggested automation, awaiting a human yes.

    This is the only thing the LLM module is allowed to return. It is inert
    data: there is no ``apply()`` here and there must never be one, because the
    moment a proposal can act on itself the approval step becomes decorative.
    Applying one is the rule engine's job, after a person has agreed.
    """

    title: str
    #: Plain-language rendering shown to the customer for approval. If this
    #: cannot be written clearly, the automation is too complicated to offer.
    explanation: str
    #: The rule definition, as data. Never generated code.
    rule: Dict[str, Any]
    source: str = "llm"
    confidence: float = 0.0
