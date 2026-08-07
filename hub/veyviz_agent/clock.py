"""Clock injection for the hub.

The hub is developed against a virtual clock running a month in a second, and
shipped against wall time. Both satisfy :class:`Clock`, so no module below ever
needs to know which one it has -- and none of them may call ``time`` directly.
A three-month appliance baseline that took three months to test would simply
never be tested.
"""

from __future__ import annotations

import sched
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional, Protocol, runtime_checkable

__all__ = ["Clock", "RealClock", "IST"]

IST = timezone(timedelta(hours=5, minutes=30), name="IST")


@runtime_checkable
class Clock(Protocol):
    """What the hub needs from time.

    Deliberately the subset of ``sim.clock.VirtualClock`` the hub uses, so the
    simulator's clock satisfies this without an adapter.
    """

    @property
    def now(self) -> datetime: ...

    def every(self, period: float, callback: Callable[[], None], *, name: str = "") -> Any: ...

    def after(self, delay: float, callback: Callable[[], None], *, name: str = "") -> Any: ...

    def cancel(self, handle: Any) -> None: ...


class _Handle:
    __slots__ = ("event", "cancelled")

    def __init__(self) -> None:
        self.event: Any = None
        self.cancelled = False


class RealClock:
    """Wall time, for production.

    Never used in tests. ``tools/check_no_wallclock.py`` allows ``time`` here
    and nowhere else in the hub, which is what keeps the ban meaningful instead
    of aspirational.
    """

    def __init__(self, tz: timezone = IST) -> None:
        self._tz = tz
        self._sched = sched.scheduler(time.monotonic, time.sleep)  # noqa: wallclock
        self._thread: Optional[threading.Thread] = None
        self._running = False

    @property
    def now(self) -> datetime:
        return datetime.now(self._tz)  # noqa: wallclock

    def every(self, period: float, callback: Callable[[], None], *, name: str = "") -> Any:
        handle = _Handle()

        def _fire() -> None:
            if handle.cancelled:
                return
            try:
                callback()
            finally:
                if not handle.cancelled:
                    handle.event = self._sched.enter(period, 1, _fire)

        handle.event = self._sched.enter(period, 1, _fire)
        self._ensure_running()
        return handle

    def after(self, delay: float, callback: Callable[[], None], *, name: str = "") -> Any:
        handle = _Handle()

        def _fire() -> None:
            if not handle.cancelled:
                callback()

        handle.event = self._sched.enter(delay, 1, _fire)
        self._ensure_running()
        return handle

    def cancel(self, handle: Any) -> None:
        if handle is None or getattr(handle, "cancelled", False):
            return
        handle.cancelled = True
        try:
            self._sched.cancel(handle.event)
        except ValueError:
            pass  # already fired

    def _ensure_running(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._sched.run, name="veyviz-clock", daemon=True
        )
        self._thread.start()
