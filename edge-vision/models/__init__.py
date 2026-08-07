"""Model loading and the detector interface.

`models.base` is the contract; everything else here is an implementation of it.
Import from `models.base` when you are writing pipeline code, and from
`models.registry` when you are turning a config file into an object.

Nothing in this package is imported eagerly: `models/rfdetr.py` pulls in torch,
and a laptop running the unit suite must never pay for that.
"""

from __future__ import annotations

from models.base import (
    BaseDetector,
    Detector,
    DetectorSpec,
    DetectorUnavailable,
    LicenceRefused,
    is_network_copyleft,
)

__all__ = [
    "BaseDetector",
    "Detector",
    "DetectorSpec",
    "DetectorUnavailable",
    "LicenceRefused",
    "is_network_copyleft",
]
