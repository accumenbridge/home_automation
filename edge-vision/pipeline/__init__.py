"""Veyviz edge vision: RTSP in, events and clips out, nothing over the wire.

Phase 6 of `docs/architecture.md`. This package runs on an RK3588-class box on
the customer's LAN, pulls RTSP from cameras they already own, and tells the hub
what it saw. Frames stay on the box; the hub receives metadata and a clip
identifier.

The layer boundary from `docs/architecture.md` Rule 2 holds here too, one level
up: this box reports *what happened*, and the hub decides *what it means*. It
does not know whether the house is armed, it does not decide whether a phone
buzzes, and it never switches anything.

Import the stages directly (`from pipeline.tracker import IoUTracker`) rather
than through this module: `pipeline.build` pulls in the model registry, and a
process that only needs `pipeline.types` should not pay for that.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.1.0"
