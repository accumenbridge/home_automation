"""The Veyviz hub agent -- the only bespoke runtime code in the stack.

Home Assistant handles device transport and state; everything Veyviz actually
decides lives here. Nothing in this package may import ``sim``: the hub runs
against real hardware, and a dependency on the simulator would be a dependency
that cannot ship.
"""

__all__ = ["agent", "types", "clock"]
