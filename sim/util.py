"""Small helpers shared across the whole simulator.

Deliberately tiny and deliberately dependency-free: everything here is imported
by both the world model and the device layer, so anything with an import of its
own would create a cycle between the two halves of the tree.
"""

from __future__ import annotations

__all__ = ["clamp"]


def clamp(value: float, low: float, high: float) -> float:
    """Constrain ``value`` to ``[low, high]``.

    Written as two comparisons rather than ``min(max(...))`` because ``min``
    and ``max`` propagate NaN differently depending on argument order, and a
    silently-NaN room temperature is far harder to find than a loud one.
    """
    return low if value < low else high if value > high else value
