"""OTA orchestration: staged rollout, boot verification, automatic rollback.

THE ROLLBACK IS THE POINT
-------------------------
A switch module is behind a wall plate, screwed to a back box, wired into the
house. A distribution-board node is behind a panel a customer is not supposed to
open. An update that leaves one of those unable to boot is not an incident
report, it is a van, a technician, a morning, and a customer who watched their
lights stop working because we pushed something. Multiply by a hundred houses on
a bad Tuesday.

So the sequence here is: push to one node, watch it come back, watch it *stay*
back, and only then push to anyone else. If it does not come back, put the old
image on it before touching anything else. If it cannot be put back, stop the
rollout entirely and tell somebody -- because at that point there is a house
with a dead module in it and the family needs to hear that from us rather than
from a light switch.

WHAT "CAME BACK" MEANS, PRECISELY
---------------------------------
Three facts, all of which must hold, all of which arrive over the device API:

1. ``<node>.status`` -- the connectivity binary sensor -- reads true.
2. ``<node>.veyviz_version`` reads the version we pushed. A node that came back
   on the *old* image did not take the update; that is a failed upload, not a
   success.
3. ``<node>.uptime`` climbs without resetting for the soak window.

Point 3 is the one that is usually missing, and it is the one that matters. A
node in a boot loop reconnects, publishes its new version, and looks perfect for
four seconds at a time. Watching only for "it came back" ships a boot loop to
the whole fleet. :data:`DEFAULT_SOAK_S` is how long it has to keep coming back
for, and :attr:`NodeUpdate.boots` is what catches it.

WHY SAFE MODE DOES NOT MAKE THIS UNNECESSARY
--------------------------------------------
``firmware/packages/base.yaml`` enables ESPHome's ``safe_mode``, so a failed OTA
normally lands in a reachable recovery image rather than a brick. That is the
first net, and it is why rollback here can usually just push the old image and
succeed. It is not the last net: safe mode does not help against firmware that
boots, runs, and crashes ninety seconds later, which is exactly what a soak
window and a rollback are for.

WHAT IS NEVER UPDATED WHILE IT IS MOVING
-----------------------------------------
A reboot mid-OTA opens every non-latching contact on the node. On a geyser that
is the safe direction. On a gate barrier with a car under it, it is not, so
:data:`DEFAULT_BUSY_ENTITIES` names the entities whose truthiness defers an
update to a later attempt. Deferring costs a rollout an hour. The alternative
costs somebody a bonnet.

ORDER
-----
Canary first, and the canary is chosen to be the node whose failure is cheapest
to recover: a surface-mounted presence sensor, not the distribution board. The
DB and utility nodes go last, in the smallest wave, because they are the two
that carry a 3 kW element and a borewell pump and are the hardest to reach.
"""

from __future__ import annotations

import hashlib
import logging
import math
import shutil
import subprocess  # noqa: S404 - the ESPHome uploader is a subprocess by design
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
)

from veyviz_agent.types import Alert, AlertTier

_LOG = logging.getLogger("veyviz.fleet")

__all__ = [
    "FleetModule",
    "Firmware",
    "NodeUpdate",
    "NodeState",
    "Rollout",
    "RolloutState",
    "Uploader",
    "EsphomeOtaUploader",
    "UploadError",
    "DEFAULT_BOOT_TIMEOUT_S",
    "DEFAULT_SOAK_S",
    "DEFAULT_TICK_S",
    "DEFAULT_BUSY_ENTITIES",
    "DEFAULT_CANARY_PREFERENCE",
    "DEFAULT_DEFER_LAST",
    "VERSION_ENTITY",
    "UPTIME_ENTITY",
    "STATUS_ENTITY",
]

#: Diagnostic entities every Veyviz node publishes -- see
#: ``firmware/packages/base.yaml``. These three are the whole of the evidence
#: this module gets, because the hub may only read what arrives over the API.
VERSION_ENTITY = "veyviz_version"
UPTIME_ENTITY = "uptime"
STATUS_ENTITY = "status"

#: How long a node has to come back with the new version before it is treated as
#: a boot failure. An ESP32-C3 boots in under two seconds; two minutes is
#: generous enough to cover a slow flash write and a WiFi reassociation.
DEFAULT_BOOT_TIMEOUT_S = 120.0

#: How long it must then keep running without rebooting. Ten minutes covers the
#: crash-after-a-while failures that a reconnect check misses entirely -- a
#: watchdog reset from a stack overflow in a rarely-hit path, most often.
DEFAULT_SOAK_S = 600.0

#: How often the state machine is evaluated.
DEFAULT_TICK_S = 15.0

#: Entities whose truthiness means "do not reboot this node right now".
DEFAULT_BUSY_ENTITIES: Tuple[str, ...] = ("barrier_motor", "pump_contactor")

#: Node-name fragments preferred as the canary: cheap to reach, cheap to lose.
DEFAULT_CANARY_PREFERENCE: Tuple[str, ...] = ("presence", "gate")

#: Node-name fragments held back to the final wave: behind panels, on safety
#: loads, and the ones a site visit is most expensive for.
DEFAULT_DEFER_LAST: Tuple[str, ...] = ("db", "utility", "pump")


class UploadError(RuntimeError):
    """The image did not get onto the node."""


class NodeState(str, Enum):
    """Where one node is in its update."""

    #: In the rollout, not yet started.
    PENDING = "pending"
    #: Deferred this pass -- something on the node is moving. Retried later.
    DEFERRED = "deferred"
    UPLOADING = "uploading"
    #: Image accepted; waiting for the node to come back with it.
    VERIFYING = "verifying"
    #: Back with the new version; waiting out the soak window.
    SOAKING = "soaking"
    #: Came back, stayed back. Done.
    HEALTHY = "healthy"
    #: Putting the old image back on.
    ROLLING_BACK = "rolling_back"
    #: Old image restored and verified. Counted as a failure of the new image.
    ROLLED_BACK = "rolled_back"
    #: The upload itself failed; the node is still on the old image, untouched.
    UPLOAD_FAILED = "upload_failed"
    #: Did not come back, and could not be put back. A site visit.
    QUARANTINED = "quarantined"
    #: Not attempted -- the rollout halted before reaching this node.
    SKIPPED = "skipped"


#: States a node is finished in. The wave advances when every node is in one.
TERMINAL_STATES = frozenset(
    {
        NodeState.HEALTHY,
        NodeState.ROLLED_BACK,
        NodeState.UPLOAD_FAILED,
        NodeState.QUARANTINED,
        NodeState.SKIPPED,
    }
)

#: Terminal states that count against the rollout's failure budget.
FAILURE_STATES = frozenset(
    {NodeState.ROLLED_BACK, NodeState.UPLOAD_FAILED, NodeState.QUARANTINED}
)


class RolloutState(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    #: Stopped on purpose, part-way. The remaining nodes keep the old image,
    #: which is the correct outcome of discovering a bad build.
    HALTED = "halted"
    COMPLETE = "complete"


@dataclass(frozen=True)
class Firmware:
    """One built image, identified by the version string the node reports.

    Attributes:
        version: what ``<node>.veyviz_version`` will read once it is running.
            This is the whole verification key, so it must change on every
            build -- two different images claiming ``0.1.0`` would make a
            rollback unverifiable.
        device_type: which node type this image is for. An image flashed to the
            wrong device type is a brick, so :meth:`FleetModule.plan` refuses
            the mismatch rather than trusting the caller.
        path: where the binary is, for the uploader.
        sha256: integrity, checked before the image is offered to a node.
        notes: what changed. Ends up in the rollout record.
    """

    version: str
    device_type: str
    path: Optional[str] = None
    sha256: Optional[str] = None
    notes: str = ""

    def verify(self) -> bool:
        """Does the file on disk match :attr:`sha256`?

        ``True`` when there is nothing to check -- no path or no digest -- so
        that a fleet driven by an uploader which fetches its own images is not
        forced to invent one. When both are present the check is real, and a
        mismatch stops the rollout before anything is written to a node.
        """
        if not self.path or not self.sha256:
            return True
        try:
            digest = hashlib.sha256(Path(self.path).read_bytes()).hexdigest()
        except OSError:
            return False
        return digest == self.sha256

    def as_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "device_type": self.device_type,
            "sha256": self.sha256,
            "notes": self.notes,
        }


class Uploader(Protocol):
    """Puts an image onto a node.

    May block for as long as flashing takes; it is called from a worker thread,
    never from the agent's clock thread and never from anything a customer is
    waiting on.

    Returns True when the node accepted the image. Raising :class:`UploadError`
    and returning False are the same outcome to this module.
    """

    def upload(self, node: str, firmware: Firmware) -> bool: ...


class EsphomeOtaUploader:
    """Shells out to ``esphome upload``. The production uploader.

    ESPHome's OTA is a small authenticated protocol over TCP 3232, and the tool
    that speaks it correctly is ESPHome itself. Reimplementing it here to avoid
    a subprocess would be a hundred lines of hand-rolled crypto whose failure
    mode is a bricked module -- the trade is not close.

    Args:
        config_dir: directory holding ``firmware/devices/<node>.yaml``.
        binary: the ``esphome`` executable. Resolved on ``PATH`` by default, in
            the ESPHome venv the Makefile builds.
        timeout_s: hard limit on one upload. Exceeding it is an upload failure,
            not a hang -- a rollout that stalls forever on one node is a rollout
            nobody will ever run again.
        device_for: maps a hub device name (``sw_bed1``) to the ESPHome config
            stem (``sw-bed1``). Defaults to swapping underscores for hyphens,
            which is the convention in ``firmware/devices/``.
    """

    def __init__(
        self,
        config_dir: str,
        *,
        binary: str = "esphome",
        timeout_s: float = 600.0,
        device_for: Optional[Mapping[str, str]] = None,
    ) -> None:
        self.config_dir = Path(config_dir)
        self.binary = binary
        self.timeout_s = float(timeout_s)
        self.device_for = dict(device_for or {})

    def config_for(self, node: str) -> Path:
        stem = self.device_for.get(node, node.replace("_", "-"))
        return self.config_dir / f"{stem}.yaml"

    def upload(self, node: str, firmware: Firmware) -> bool:
        executable = shutil.which(self.binary)
        if executable is None:
            raise UploadError(
                f"{self.binary!r} is not on PATH; run `make firmware-toolchain`"
            )
        config = self.config_for(node)
        if not config.exists():
            raise UploadError(f"no ESPHome config for {node} at {config}")
        command = [executable, "upload", str(config)]
        if firmware.path:
            command += ["--file", firmware.path]
        try:
            result = subprocess.run(  # noqa: S603 - fixed argv, no shell
                command,
                capture_output=True,
                timeout=self.timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise UploadError(f"upload to {node} timed out") from exc
        except OSError as exc:
            raise UploadError(f"could not run {self.binary}: {exc}") from exc
        if result.returncode != 0:
            tail = result.stderr.decode("utf-8", "replace").strip()[-400:]
            raise UploadError(f"esphome upload to {node} failed: {tail}")
        return True


@dataclass
class NodeUpdate:
    """One node's journey through one rollout."""

    node: str
    target: Firmware
    previous: Optional[Firmware] = None
    from_version: Optional[str] = None
    state: NodeState = NodeState.PENDING
    wave: int = 0
    attempts: int = 0
    #: Reboots observed since the image was accepted. One is expected -- the
    #: node restarts into the new image. More than one inside the soak window is
    #: a boot loop.
    boots: int = 0
    started_at: Optional[datetime] = None
    deadline_at: Optional[datetime] = None
    soak_until: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    reason: str = ""
    #: Last uptime reading, used to spot a reset.
    last_uptime: Optional[float] = None
    #: Passes this node has been held back because something on it was moving.
    defers: int = 0

    @property
    def failed(self) -> bool:
        return self.state in FAILURE_STATES

    @property
    def done(self) -> bool:
        return self.state in TERMINAL_STATES

    def as_dict(self) -> Dict[str, Any]:
        return {
            "node": self.node,
            "state": self.state.value,
            "wave": self.wave,
            "from_version": self.from_version,
            "to_version": self.target.version,
            "attempts": self.attempts,
            "boots": self.boots,
            "reason": self.reason,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


@dataclass
class Rollout:
    """A staged rollout of one image across a set of nodes."""

    firmware: Firmware
    waves: Tuple[Tuple[str, ...], ...]
    updates: Dict[str, NodeUpdate] = field(default_factory=dict)
    wave_index: int = 0
    state: RolloutState = RolloutState.PENDING
    max_failures: int = 1
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    reason: str = ""

    @property
    def nodes(self) -> Tuple[str, ...]:
        return tuple(node for wave in self.waves for node in wave)

    @property
    def current_wave(self) -> Tuple[str, ...]:
        if 0 <= self.wave_index < len(self.waves):
            return self.waves[self.wave_index]
        return ()

    @property
    def failures(self) -> int:
        return sum(1 for update in self.updates.values() if update.failed)

    @property
    def healthy(self) -> int:
        return sum(
            1 for update in self.updates.values() if update.state is NodeState.HEALTHY
        )

    @property
    def running(self) -> bool:
        return self.state is RolloutState.RUNNING

    def as_dict(self) -> Dict[str, Any]:
        return {
            "firmware": self.firmware.as_dict(),
            "state": self.state.value,
            "wave_index": self.wave_index,
            "waves": [list(wave) for wave in self.waves],
            "failures": self.failures,
            "healthy": self.healthy,
            "max_failures": self.max_failures,
            "reason": self.reason,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "nodes": {name: update.as_dict() for name, update in self.updates.items()},
        }


def _number(value: Any) -> Optional[float]:
    """A float from a device reading, or ``None`` when it is not one.

    ``UNAVAILABLE`` raises on ``__float__`` rather than converting, which is the
    behaviour this function exists to absorb: an unknown uptime is not a zero
    uptime, and treating it as one would read as a reboot every time a node
    disconnects.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _text(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value else None


class FleetModule:
    """OTA orchestration, as an agent module. Registered as ``"fleet"``.

    Args:
        uploader: how an image gets onto a node. ``None`` means updates are
            planned and reported but never attempted, which is the correct
            state for a hub with no build server behind it.
        library: known images by version, so a rollback has something to put
            back. Without the previous image a failed node cannot be recovered
            remotely -- see :meth:`_begin_rollback`, which quarantines rather
            than pretending.
        boot_timeout_s: how long a node has to come back with the new version.
        soak_s: how long it must then run without rebooting.
        tick_s: state machine cadence, on the injected clock.
        max_failures: failures tolerated across the whole rollout before it
            halts. **Zero by default.** The canary wave exists precisely to
            find out that a build is bad; having found out, carrying on to the
            rest of the house is not a judgement call. Raise it only for a
            fleet-wide rollout across many sites, where one flaky node is not
            evidence about the build.
        max_defers: passes a node may be held back for being busy or offline
            before it is skipped and left on the old image.
        busy_entities: entity object_ids whose truthiness defers a node's
            update. See :data:`DEFAULT_BUSY_ENTITIES`.
        worker: run uploads on a background thread. ``False`` runs them inline,
            which is what keeps a virtual-clock test deterministic.
    """

    #: Injected by ``agent.register``.
    agent: Any = None

    def __init__(
        self,
        *,
        uploader: Optional[Uploader] = None,
        library: Optional[Mapping[str, Firmware]] = None,
        boot_timeout_s: float = DEFAULT_BOOT_TIMEOUT_S,
        soak_s: float = DEFAULT_SOAK_S,
        tick_s: float = DEFAULT_TICK_S,
        max_failures: int = 0,
        max_defers: int = 40,
        busy_entities: Sequence[str] = DEFAULT_BUSY_ENTITIES,
        canary_preference: Sequence[str] = DEFAULT_CANARY_PREFERENCE,
        defer_last: Sequence[str] = DEFAULT_DEFER_LAST,
        worker: bool = True,
    ) -> None:
        self.uploader = uploader
        self.library: Dict[str, Firmware] = dict(library or {})
        self.boot_timeout_s = float(boot_timeout_s)
        self.soak_s = float(soak_s)
        self.tick_s = float(tick_s)
        self.max_failures = int(max_failures)
        self.max_defers = int(max_defers)
        self.busy_entities = tuple(busy_entities)
        self.canary_preference = tuple(canary_preference)
        self.defer_last = tuple(defer_last)
        self.use_worker = bool(worker)

        self.rollout: Optional[Rollout] = None
        #: Finished rollouts, oldest first. The fleet's own history.
        self.history: List[Dict[str, Any]] = []
        self._handle: Any = None
        self._lock = threading.RLock()
        #: node -> (ok, error) filled in by an upload worker.
        self._results: Dict[str, Tuple[bool, str]] = {}
        self._threads: Dict[str, threading.Thread] = {}

    # -------------------------------------------------------- module protocol

    def start(self) -> None:
        agent = self.agent
        if agent is not None and self.tick_s > 0:
            self._handle = agent.every(self.tick_s, self.tick, name="fleet")

    def stop(self) -> None:
        agent = self.agent
        if self._handle is not None and agent is not None:
            try:
                agent.clock.cancel(self._handle)
            except Exception:  # pragma: no cover - teardown must not raise
                pass
            self._handle = None
        for thread in list(self._threads.values()):
            thread.join(timeout=5.0)
        self._threads.clear()

    def on_state(self, key: str, value: Any) -> None:
        """React to a node's own report of itself.

        Only three entities matter, and all three are diagnostics the firmware
        publishes on every node. Reacting to the push rather than waiting for
        the next tick is what makes a healthy update finish promptly; the tick
        is what catches a node that says nothing at all.
        """
        rollout = self.rollout
        if rollout is None or not rollout.running:
            return
        node, _, object_id = key.partition(".")
        update = rollout.updates.get(node)
        if update is None:
            return
        if object_id == UPTIME_ENTITY:
            self._note_uptime(update, _number(value))
        elif object_id == VERSION_ENTITY and _text(value):
            self._evaluate(update)

    def _note_uptime(self, update: NodeUpdate, uptime: Optional[float]) -> None:
        """Track reboots. A falling uptime is a node that restarted."""
        if uptime is None:
            # UNAVAILABLE: the node is unreachable, which the deadline handles.
            # It is emphatically not a reboot, and counting it as one would
            # roll back every node whose WiFi blinked.
            return
        previous = update.last_uptime
        update.last_uptime = uptime
        if previous is not None and uptime < previous:
            update.boots += 1
        elif previous is None and update.state is NodeState.VERIFYING:
            # First reading after the upload. If it is small the node has just
            # restarted into the new image; a large one means it never did.
            if uptime <= self.boot_timeout_s:
                update.boots += 1

    # ------------------------------------------------------------- planning

    def register_firmware(self, firmware: Firmware) -> Firmware:
        """Add an image to the library so a rollback can reach for it."""
        self.library[firmware.version] = firmware
        return firmware

    def known_nodes(self) -> Tuple[str, ...]:
        """Every device the hub is connected to, in a stable order."""
        return tuple(sorted((getattr(self.agent, "clients", None) or {}).keys()))

    def version_of(self, node: str) -> Optional[str]:
        """What ``node`` says it is running, or ``None`` if it has not said."""
        return _text(self._state_of(f"{node}.{VERSION_ENTITY}"))

    def device_type_of(self, node: str) -> Optional[str]:
        return _text(self._state_of(f"{node}.device_type"))

    def plan(
        self,
        firmware: Firmware,
        nodes: Optional[Iterable[str]] = None,
        *,
        wave_fraction: float = 0.34,
        max_failures: Optional[int] = None,
    ) -> Rollout:
        """Work out who gets the image, in what order, in how many waves.

        Args:
            firmware: the image.
            nodes: candidates. Defaults to every connected device whose
                ``device_type`` matches the image, plus any whose type the hub
                has not heard yet -- a node that has not published its type is
                a candidate the operator must decide about, not one silently
                skipped.
            wave_fraction: share of the remaining nodes per wave after the
                canary.
            max_failures: override the module default for this rollout.

        Returns:
            A :class:`Rollout` in ``PENDING``. Nothing has been sent.

        Raises:
            ValueError: the image fails its own checksum, or no node matches.
        """
        if not firmware.verify():
            raise ValueError(
                f"firmware {firmware.version} does not match its sha256; "
                "refusing to plan a rollout of an image we cannot vouch for"
            )
        candidates = list(nodes) if nodes is not None else list(self.known_nodes())
        eligible = [
            node
            for node in candidates
            if self._type_matches(node, firmware)
            and self.version_of(node) != firmware.version
        ]
        if not eligible:
            raise ValueError(
                f"no node needs {firmware.version}: nothing matches device_type "
                f"{firmware.device_type!r}, or everything is already on it"
            )
        ordered = self._rollout_order(eligible)
        waves = self._waves(ordered, wave_fraction)
        rollout = Rollout(
            firmware=firmware,
            waves=waves,
            max_failures=self.max_failures if max_failures is None else int(max_failures),
        )
        for index, wave in enumerate(waves):
            for node in wave:
                current = self.version_of(node)
                rollout.updates[node] = NodeUpdate(
                    node=node,
                    target=firmware,
                    previous=self.library.get(current) if current else None,
                    from_version=current,
                    wave=index,
                )
        return rollout

    def _type_matches(self, node: str, firmware: Firmware) -> bool:
        reported = self.device_type_of(node)
        return reported is None or reported == firmware.device_type

    def _rollout_order(self, nodes: Sequence[str]) -> List[str]:
        """Cheapest-to-recover first, hardest-to-reach last. Deterministic.

        A rollout whose order depends on dictionary iteration is a rollout that
        cannot be reproduced after it goes wrong, so the sort key is explicit
        and the tie-break is the node's name.
        """

        def rank(node: str) -> Tuple[int, str]:
            lowered = node.lower()
            if any(fragment in lowered for fragment in self.defer_last):
                return (2, node)
            if any(fragment in lowered for fragment in self.canary_preference):
                return (0, node)
            return (1, node)

        return sorted(nodes, key=rank)

    @staticmethod
    def _waves(ordered: Sequence[str], fraction: float) -> Tuple[Tuple[str, ...], ...]:
        """One canary, then geometric waves. Never one big wave.

        The canary is a wave of exactly one because a rollout's whole job is to
        find out whether the image works on real hardware, and two nodes bricked
        is not twice the information of one.
        """
        if not ordered:
            return ()
        waves: List[Tuple[str, ...]] = [(ordered[0],)]
        rest = list(ordered[1:])
        step = max(1, int(math.ceil(len(rest) * max(0.01, min(1.0, fraction)))))
        while rest:
            waves.append(tuple(rest[:step]))
            rest = rest[step:]
        return tuple(waves)

    # -------------------------------------------------------------- driving

    def start_rollout(self, rollout: Rollout) -> Rollout:
        """Begin. The canary wave is dispatched on the next :meth:`tick`."""
        with self._lock:
            if self.rollout is not None and self.rollout.running:
                raise RuntimeError(
                    "a rollout is already running; two images in flight across "
                    "one house is how a node ends up with neither"
                )
            rollout.state = RolloutState.RUNNING
            rollout.started_at = self._now()
            self.rollout = rollout
        self._log_event(
            "fleet.rollout_started",
            version=rollout.firmware.version,
            nodes=list(rollout.nodes),
            waves=len(rollout.waves),
        )
        _LOG.info(
            "rollout of %s started across %d node(s) in %d wave(s)",
            rollout.firmware.version,
            len(rollout.nodes),
            len(rollout.waves),
        )
        self.tick()
        return rollout

    def update(
        self, firmware: Firmware, nodes: Optional[Iterable[str]] = None, **kwargs: Any
    ) -> Rollout:
        """Plan and start in one call."""
        return self.start_rollout(self.plan(firmware, nodes, **kwargs))

    def halt(self, reason: str) -> None:
        """Stop the rollout where it is. Untouched nodes keep the old image."""
        rollout = self.rollout
        if rollout is None or not rollout.running:
            return
        rollout.state = RolloutState.HALTED
        rollout.reason = reason
        rollout.finished_at = self._now()
        for update in rollout.updates.values():
            if update.state in (NodeState.PENDING, NodeState.DEFERRED):
                update.state = NodeState.SKIPPED
                update.reason = "rollout halted before this wave"
        self._log_event(
            "fleet.rollout_halted", version=rollout.firmware.version, reason=reason
        )
        self._raise(
            Alert(
                type="fleet_rollout_halted",
                tier=AlertTier.INFORMATIONAL,
                message=(
                    f"firmware {rollout.firmware.version} stopped after "
                    f"{rollout.failures} failure(s): {reason}. "
                    f"{len(self._skipped(rollout))} node(s) kept the old image."
                ),
                detail={"version": rollout.firmware.version, "reason": reason},
            )
        )
        self._finish(rollout)

    @staticmethod
    def _skipped(rollout: Rollout) -> List[str]:
        return [
            name
            for name, update in rollout.updates.items()
            if update.state is NodeState.SKIPPED
        ]

    def tick(self) -> None:
        """Advance every node in the current wave. Called on the injected clock."""
        rollout = self.rollout
        if rollout is None or not rollout.running:
            return
        self._collect_results(rollout)
        for node in rollout.current_wave:
            update = rollout.updates.get(node)
            if update is not None and not update.done:
                self._advance(update)
        self._advance_wave(rollout)

    # ------------------------------------------------------- the per-node work

    def _advance(self, update: NodeUpdate) -> None:
        state = update.state
        if state in (NodeState.PENDING, NodeState.DEFERRED):
            self._maybe_upload(update)
        elif state in (NodeState.VERIFYING, NodeState.SOAKING):
            self._evaluate(update)
        elif state is NodeState.ROLLING_BACK:
            self._check_rollback(update)
        # UPLOADING is waiting on a worker; _collect_results moves it on.

    def _maybe_upload(self, update: NodeUpdate) -> None:
        if self.uploader is None:
            update.state = NodeState.UPLOAD_FAILED
            update.reason = "no uploader configured on this hub"
            update.finished_at = self._now()
            return
        held = self._busy_reason(update.node) or (
            None if self._connected(update.node) else "node is not connected"
        )
        if held is not None:
            update.state = NodeState.DEFERRED
            update.reason = held
            update.defers += 1
            if update.defers > self.max_defers:
                # A node that has been unavailable for the whole rollout is not
                # updated by waiting longer, and a wave that never settles
                # blocks every wave behind it. It keeps the old image, which is
                # a working image, and the operator is told in the record.
                update.state = NodeState.SKIPPED
                update.reason = f"{held}; still true after {update.defers} passes"
                update.finished_at = self._now()
                self._log_event(
                    "fleet.node_skipped", node=update.node, reason=update.reason
                )
            return
        update.state = NodeState.UPLOADING
        update.attempts += 1
        update.started_at = self._now()
        update.reason = ""
        self._dispatch(update.node, update.target)

    def _busy_reason(self, node: str) -> Optional[str]:
        """Is something on this node moving? Then it is not being rebooted.

        Truthiness only, and an unknown reading is not busy: a node whose
        contactor entity reads UNAVAILABLE is one the hub cannot see, and it
        will fail the connectivity check on the next line anyway.
        """
        for object_id in self.busy_entities:
            value = self._state_of(f"{node}.{object_id}")
            if value is True:
                return f"{object_id} is energised; not rebooting a moving load"
        return None

    def _dispatch(self, node: str, firmware: Firmware) -> None:
        """Run one upload, on a worker thread unless told otherwise."""

        def _work() -> None:
            try:
                ok = bool(self.uploader.upload(node, firmware))  # type: ignore[union-attr]
                error = "" if ok else "uploader declined the image"
            except Exception as exc:
                ok = False
                error = f"{type(exc).__name__}: {exc}"
            with self._lock:
                self._results[node] = (ok, error)
                self._threads.pop(node, None)

        if not self.use_worker:
            _work()
            # Apply it now rather than a tick later: with no worker thread the
            # upload has already finished by the time this returns, and making
            # the caller wait for the next tick would only make the state
            # machine harder to reason about in a test.
            rollout = self.rollout
            if rollout is not None:
                self._collect_results(rollout)
            return
        thread = threading.Thread(target=_work, name=f"veyviz-ota-{node}", daemon=True)
        with self._lock:
            self._threads[node] = thread
        thread.start()

    def _collect_results(self, rollout: Rollout) -> None:
        with self._lock:
            results = dict(self._results)
            self._results.clear()
        for node, (ok, error) in results.items():
            update = rollout.updates.get(node)
            if update is None:
                continue
            if update.state is NodeState.UPLOADING:
                self._on_upload_result(update, ok, error)
            elif update.state is NodeState.ROLLING_BACK:
                self._on_rollback_result(update, ok, error)

    def _on_upload_result(self, update: NodeUpdate, ok: bool, error: str) -> None:
        now = self._now()
        if not ok:
            # The node never took the image, so there is nothing to roll back:
            # it is still running what it was running. Counted as a failure
            # because a build that will not upload is still a bad build.
            update.state = NodeState.UPLOAD_FAILED
            update.reason = error or "upload failed"
            update.finished_at = now
            self._log_event(
                "fleet.upload_failed", node=update.node, reason=update.reason
            )
            _LOG.warning("upload to %s failed: %s", update.node, update.reason)
            return
        update.state = NodeState.VERIFYING
        update.boots = 0
        update.last_uptime = None
        update.deadline_at = self._deadline(self.boot_timeout_s)
        self._log_event(
            "fleet.uploaded", node=update.node, version=update.target.version
        )
        self._evaluate(update)

    def _evaluate(self, update: NodeUpdate) -> None:
        """Has this node come back, and has it stayed back?"""
        now = self._now()
        reported = self.version_of(update.node)
        online = self._state_of(f"{update.node}.{STATUS_ENTITY}") is True
        uptime = _number(self._state_of(f"{update.node}.{UPTIME_ENTITY}"))
        if uptime is not None:
            self._note_uptime(update, uptime)

        if update.state is NodeState.VERIFYING:
            if online and reported == update.target.version:
                update.state = NodeState.SOAKING
                update.soak_until = self._deadline(self.soak_s)
                # The reboot into the new image is expected and does not count
                # against the boot-loop budget; the soak window starts here.
                update.boots = 0
                return
            if now is not None and update.deadline_at is not None and now >= update.deadline_at:
                self._begin_rollback(
                    update,
                    reason=(
                        f"did not come back on {update.target.version} within "
                        f"{self.boot_timeout_s:.0f}s"
                        + (f" (reports {reported})" if reported else " (silent)")
                    ),
                )
            return

        if update.state is NodeState.SOAKING:
            if update.boots > 0:
                self._begin_rollback(
                    update,
                    reason=(
                        f"rebooted {update.boots} time(s) inside the "
                        f"{self.soak_s:.0f}s soak window -- boot loop"
                    ),
                )
                return
            if reported is not None and reported != update.target.version:
                self._begin_rollback(
                    update,
                    reason=f"fell back to {reported} during the soak window",
                )
                return
            if now is not None and update.soak_until is not None and now >= update.soak_until:
                update.state = NodeState.HEALTHY
                update.finished_at = now
                update.reason = "came back and stayed back"
                self._log_event(
                    "fleet.verified", node=update.node, version=update.target.version
                )
                _LOG.info("%s is healthy on %s", update.node, update.target.version)

    # ------------------------------------------------------------- rollback

    def _begin_rollback(self, update: NodeUpdate, *, reason: str) -> None:
        """Put the old image back. If we cannot, say so loudly.

        The "cannot" case is a node that failed to boot and whose previous image
        the hub does not hold. There is nothing clever to do there and nothing
        honest to say except that somebody has to go to the house -- so it is a
        SAFETY alert, because the wall switch on that node has stopped working
        and the customer is going to find out one way or another.
        """
        update.reason = reason
        self._log_event("fleet.boot_failed", node=update.node, reason=reason)
        _LOG.error("%s failed to boot %s: %s", update.node, update.target.version, reason)

        previous = update.previous or (
            self.library.get(update.from_version) if update.from_version else None
        )
        if previous is None or self.uploader is None:
            self._quarantine(
                update,
                reason=(
                    f"{reason}; no previous image is available to restore"
                    if self.uploader is not None
                    else f"{reason}; no uploader configured"
                ),
            )
            return
        update.previous = previous
        update.state = NodeState.ROLLING_BACK
        update.attempts += 1
        update.deadline_at = self._deadline(self.boot_timeout_s)
        self._log_event(
            "fleet.rollback_started", node=update.node, version=previous.version
        )
        self._dispatch(update.node, previous)

    def _on_rollback_result(self, update: NodeUpdate, ok: bool, error: str) -> None:
        previous = update.previous
        if not ok or previous is None:
            self._quarantine(update, reason=f"rollback upload failed: {error}")
            return
        # The old image is known good -- it is what the node was running an hour
        # ago -- so the bar for calling the rollback done is that the node comes
        # back on it. A soak window here would only delay telling the truth.
        update.state = NodeState.ROLLING_BACK
        update.deadline_at = self._deadline(self.boot_timeout_s)
        self._check_rollback(update)

    def _check_rollback(self, update: NodeUpdate) -> None:
        """Did the old image come back? If not by the deadline, quarantine.

        There is no retry here on purpose. A node that took the old image and
        still did not boot is not going to on the third attempt, and a loop that
        keeps flashing it turns a site visit into a site visit plus a worn flash
        chip.
        """
        previous = update.previous
        if previous is None:  # pragma: no cover - _begin_rollback guarantees one
            self._quarantine(update, reason="no previous image to restore")
            return
        reported = self.version_of(update.node)
        online = self._state_of(f"{update.node}.{STATUS_ENTITY}") is True
        if online and reported == previous.version:
            self._complete_rollback(update)
            return
        now = self._now()
        if now is not None and update.deadline_at is not None and now >= update.deadline_at:
            self._quarantine(
                update,
                reason=f"did not come back on {previous.version} after a rollback",
            )

    def _complete_rollback(self, update: NodeUpdate) -> None:
        previous = update.previous
        update.state = NodeState.ROLLED_BACK
        update.finished_at = self._now()
        version = previous.version if previous is not None else "the previous image"
        self._log_event("fleet.rolled_back", node=update.node, version=version)
        self._raise(
            Alert(
                type="fleet_rollback",
                tier=AlertTier.INFORMATIONAL,
                message=(
                    f"{update.node} did not boot {update.target.version} "
                    f"({update.reason}); it is back on {version} and working."
                ),
                detail={
                    "node": update.node,
                    "restored": version,
                    "attempted": update.target.version,
                },
            )
        )
        _LOG.warning("%s rolled back to %s", update.node, version)

    def _quarantine(self, update: NodeUpdate, *, reason: str) -> None:
        update.state = NodeState.QUARANTINED
        update.reason = reason
        update.finished_at = self._now()
        self._log_event("fleet.quarantined", node=update.node, reason=reason)
        self._raise(
            Alert(
                type="fleet_node_unreachable",
                tier=AlertTier.SAFETY,
                message=(
                    f"{update.node} is not responding after a firmware update "
                    f"and could not be restored ({reason}). Anything on that "
                    "module -- including its wall switches -- needs an engineer."
                ),
                detail={"node": update.node, "attempted": update.target.version},
            )
        )
        _LOG.error("%s quarantined: %s", update.node, reason)

    # ------------------------------------------------------------ wave logic

    def _advance_wave(self, rollout: Rollout) -> None:
        """Move to the next wave, or stop, once the current one has settled."""
        if rollout.failures > rollout.max_failures:
            self.halt(
                f"{rollout.failures} node(s) failed, over the budget of "
                f"{rollout.max_failures}"
            )
            return

        if any(
            not rollout.updates[node].done
            for node in rollout.current_wave
            if node in rollout.updates
        ):
            return

        rollout.wave_index += 1
        if rollout.wave_index >= len(rollout.waves):
            rollout.state = RolloutState.COMPLETE
            rollout.finished_at = self._now()
            rollout.reason = f"{rollout.healthy} node(s) on {rollout.firmware.version}"
            self._log_event(
                "fleet.rollout_complete",
                version=rollout.firmware.version,
                healthy=rollout.healthy,
                failures=rollout.failures,
            )
            _LOG.info(
                "rollout of %s complete: %d healthy, %d failed",
                rollout.firmware.version,
                rollout.healthy,
                rollout.failures,
            )
            self._finish(rollout)
            return
        _LOG.info(
            "rollout advancing to wave %d of %d",
            rollout.wave_index + 1,
            len(rollout.waves),
        )
        # Dispatch the new wave immediately rather than waiting a tick: the
        # canary has already proved the image, and a fleet that takes an extra
        # quarter-minute per wave for no reason is a fleet nobody updates.
        for node in rollout.current_wave:
            update = rollout.updates.get(node)
            if update is not None and not update.done:
                self._advance(update)

    def _finish(self, rollout: Rollout) -> None:
        self.history.append(rollout.as_dict())
        if len(self.history) > 50:
            del self.history[: len(self.history) - 50]

    # -------------------------------------------------------------- reporting

    def snapshot(self) -> Dict[str, Any]:
        """What the diagnostics page and the fleet dashboard read."""
        rollout = self.rollout
        return {
            "uploader": type(self.uploader).__name__ if self.uploader else None,
            "library": sorted(self.library),
            "boot_timeout_s": self.boot_timeout_s,
            "soak_s": self.soak_s,
            "rollout": rollout.as_dict() if rollout is not None else None,
            "versions": {
                node: self.version_of(node) for node in self.known_nodes()
            },
            "history": len(self.history),
        }

    def node_states(self) -> Dict[str, str]:
        rollout = self.rollout
        if rollout is None:
            return {}
        return {name: update.state.value for name, update in rollout.updates.items()}

    # -------------------------------------------------------------- plumbing

    def _connected(self, node: str) -> bool:
        client = (getattr(self.agent, "clients", None) or {}).get(node)
        return bool(getattr(client, "connected", False))

    def _state_of(self, key: str) -> Any:
        agent = self.agent
        if agent is None:
            return None
        try:
            return agent.state_of(key)
        except Exception:  # pragma: no cover - an unknown key is not a crash
            return None

    def _deadline(self, seconds: float) -> Optional[datetime]:
        now = self._now()
        return None if now is None else now + timedelta(seconds=seconds)

    def _now(self) -> Optional[datetime]:
        clock = getattr(self.agent, "clock", None)
        return clock.now if clock is not None else None

    def _raise(self, alert: Alert) -> None:
        agent = self.agent
        if agent is None:
            return
        try:
            agent.raise_alert(alert)
        except Exception:  # pragma: no cover - alerting must not break a rollout
            _LOG.exception("could not raise %s", alert.type)

    def _log_event(self, kind: str, **fields: Any) -> None:
        store = getattr(self.agent, "store", None)
        now = self._now()
        if store is None or now is None or not hasattr(store, "log_event"):
            return
        try:
            store.log_event(kind, now, **fields)
        except Exception:  # pragma: no cover - diagnostics must not break OTA
            _LOG.exception("could not log %s", kind)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        rollout = self.rollout
        if rollout is None:
            return "<FleetModule idle>"
        return (
            f"<FleetModule {rollout.firmware.version} {rollout.state.value} "
            f"wave={rollout.wave_index + 1}/{len(rollout.waves)}>"
        )
