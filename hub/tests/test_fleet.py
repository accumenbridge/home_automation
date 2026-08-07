"""Tests for :mod:`veyviz_agent.fleet`.

The rollback is the point, so most of this file is about firmware that does not
work. A switch module is behind a wall plate; a distribution-board node is
behind a panel. An update that leaves one unable to boot costs a van, a morning
and a customer whose lights stopped because of us -- once per house.

The failures modelled here are the ones that actually happen:

* :func:`test_a_node_that_does_not_come_back_is_rolled_back` -- the image
  uploads, the node never returns.
* :func:`test_a_boot_loop_is_caught_by_the_soak_window` -- the node *does*
  return, publishes the new version, looks perfect, and resets every forty
  seconds. A check that only asks "did it reconnect" ships this to the fleet.
* :func:`test_a_node_with_no_previous_image_is_quarantined_loudly` -- rollback
  is impossible, so the answer is a SAFETY alert rather than a retry loop.
* :func:`test_the_rollout_halts_after_the_canary_fails` -- having learned the
  build is bad, continuing is not a judgement call.

:class:`FakeNode` is a virtual ESP32 with an OTA slot: it accepts an image, may
refuse to boot it, may boot-loop, and publishes ``veyviz_version``, ``uptime``
and ``status`` over the real ``APIServer``. Everything runs on a virtual clock,
so a ten-minute soak window costs nothing.
"""

from __future__ import annotations

import ast
import heapq
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

from sim.esphome_api import UNAVAILABLE, APIClient, APIServer, DeviceInfo, EntityKind
from veyviz_agent import fleet as fleet_module
from veyviz_agent.agent import VeyvizAgent
from veyviz_agent.clock import IST
from veyviz_agent.fleet import (
    DEFAULT_BUSY_ENTITIES,
    EsphomeOtaUploader,
    Firmware,
    FleetModule,
    NodeState,
    RolloutState,
    UploadError,
)
from veyviz_agent.notify import NotifyModule
from veyviz_agent.store import Store
from veyviz_agent.types import AlertTier

START = datetime(2025, 6, 10, 2, 0, 0, tzinfo=IST)

OLD = Firmware(version="0.1.0", device_type="switch4", notes="shipping")
NEW = Firmware(version="0.2.0", device_type="switch4", notes="new dimming curve")


# ---------------------------------------------------------------------- clock


class _Timer:
    __slots__ = ("callback", "period", "cancelled", "name")

    def __init__(
        self, callback: Callable[[], None], period: Optional[float], name: str
    ) -> None:
        self.callback = callback
        self.period = period
        self.cancelled = False
        self.name = name


class FakeClock:
    """Discrete-event virtual time satisfying :class:`veyviz_agent.clock.Clock`."""

    def __init__(self, start: datetime = START) -> None:
        self._now = start
        self._heap: List[Tuple[datetime, int, _Timer]] = []
        self._seq = 0

    @property
    def now(self) -> datetime:
        return self._now

    def every(
        self, period: float, callback: Callable[[], None], *, name: str = ""
    ) -> _Timer:
        return self._schedule(period, callback, period, name)

    def after(
        self, delay: float, callback: Callable[[], None], *, name: str = ""
    ) -> _Timer:
        return self._schedule(delay, callback, None, name)

    def cancel(self, handle: Any) -> None:
        if handle is not None:
            handle.cancelled = True

    def _schedule(
        self,
        delay: float,
        callback: Callable[[], None],
        period: Optional[float],
        name: str,
    ) -> _Timer:
        timer = _Timer(callback, period, name)
        self._seq += 1
        heapq.heappush(
            self._heap, (self._now + timedelta(seconds=delay), self._seq, timer)
        )
        return timer

    def advance(self, seconds: float) -> None:
        target = self._now + timedelta(seconds=seconds)
        while self._heap and self._heap[0][0] <= target:
            when, _seq, timer = heapq.heappop(self._heap)
            self._now = when
            if timer.cancelled:
                continue
            timer.callback()
            if timer.period is not None and not timer.cancelled:
                self._seq += 1
                heapq.heappush(
                    self._heap,
                    (when + timedelta(seconds=timer.period), self._seq, timer),
                )
        self._now = target


# ----------------------------------------------------------------- fake node


class FakeNode:
    """A virtual ESP32 with an OTA slot and a range of ways to fail.

    Publishes over the real ``APIServer`` so the hub sees ``veyviz_version``,
    ``uptime`` and ``status`` exactly as it will on site -- including the fact
    that a disconnected node's readings go UNAVAILABLE rather than stale.
    """

    def __init__(
        self,
        name: str,
        clock: FakeClock,
        *,
        device_type: str = "switch4",
        version: str = OLD.version,
    ) -> None:
        self.name = name
        self.clock = clock
        self.server = APIServer(DeviceInfo(name, device_type, "aa:bb", "2025.5.0"))
        self.version_entity = self.server.add(
            "veyviz_version", "Veyviz Version", EntityKind.TEXT_SENSOR, state=version
        )
        self.type_entity = self.server.add(
            "device_type", "Device Type", EntityKind.TEXT_SENSOR, state=device_type
        )
        self.uptime = self.server.add(
            "uptime", "Uptime", EntityKind.SENSOR, state=86400.0, unit_of_measurement="s"
        )
        self.status = self.server.add(
            "status", "Status", EntityKind.BINARY_SENSOR, state=True
        )
        self.relay = self.server.add("relay1", "Relay1", EntityKind.SWITCH, state=False)
        self.client = APIClient(self.server, clock=clock)
        self.client.connect()

        #: What this node will do with the next image it is given.
        self.will_boot = True
        self.will_boot_loop = False
        self.accepts_upload = True
        self.uploads: List[str] = []

    # ------------------------------------------------------------- behaviour

    def accept(self, firmware: Firmware) -> bool:
        """Take an image and act on it, the way an ESP32 would."""
        if not self.accepts_upload:
            raise UploadError(f"{self.name}: OTA refused")
        self.uploads.append(firmware.version)
        if firmware.version == self.will_not_boot_version():
            # Flash written, node dead: no reconnect, no version, no uptime.
            self.go_dark()
            return True
        self.reboot(firmware.version)
        return True

    def will_not_boot_version(self) -> Optional[str]:
        return None if self.will_boot else NEW.version

    def go_dark(self) -> None:
        """The node is on the bench with its status LED off."""
        self.server.drop_all("no boot")

    def reboot(self, version: str) -> None:
        """Come back up on ``version``, reconnecting if the radio had gone.

        The reconnect matters: a node that failed to boot has dropped every API
        client, and the hub's cached readings for it are UNAVAILABLE. A rollback
        is only observable once the node is back on the wire.
        """
        if not self.client.connected:
            self.client.connect()
        self.version_entity.publish(version)
        self.status.publish(True)
        self.uptime.publish(2.0)

    def tick_uptime(self, seconds: float) -> None:
        """Time passes on the node. A boot-looping node resets instead."""
        current = self.uptime.state
        current = float(current) if isinstance(current, (int, float)) else 0.0
        if self.will_boot_loop and current + seconds > 40.0:
            self.uptime.publish(1.0)
        else:
            self.uptime.publish(current + seconds)


class FakeUploader:
    """Hands an image to a :class:`FakeNode`, or fails to."""

    def __init__(self, nodes: Dict[str, FakeNode]) -> None:
        self.nodes = nodes
        self.calls: List[Tuple[str, str]] = []

    def upload(self, node: str, firmware: Firmware) -> bool:
        self.calls.append((node, firmware.version))
        return self.nodes[node].accept(firmware)


# -------------------------------------------------------------------- harness


class Fleet:
    """A hub with several simulated nodes and a fleet module."""

    def __init__(self, *, names: Optional[List[str]] = None, **settings: Any) -> None:
        self.clock = FakeClock()
        self.store = Store()
        self.nodes: Dict[str, FakeNode] = {
            name: FakeNode(name, self.clock)
            for name in (names or ["sw_bed1", "sw_living", "presence_bed1", "db"])
        }
        self.uploader = FakeUploader(self.nodes)
        self.agent = VeyvizAgent(site="kochi", clock=self.clock, store=self.store)
        self.notify = self.agent.register("notify", NotifyModule())
        settings.setdefault("uploader", self.uploader)
        settings.setdefault("library", {OLD.version: OLD, NEW.version: NEW})
        settings.setdefault("worker", False)
        self.fleet: FleetModule = self.agent.register("fleet", FleetModule(**settings))
        self.agent.attach(
            None, {name: node.client for name, node in self.nodes.items()}
        )

    def advance(self, seconds: float, *, node_uptime: bool = True) -> None:
        """Advance the clock in tick-sized steps, letting the nodes run."""
        tick = self.fleet.tick_s
        remaining = seconds
        while remaining > 0:
            step = min(tick, remaining)
            if node_uptime:
                for node in self.nodes.values():
                    if node.client.connected:
                        node.tick_uptime(step)
            self.clock.advance(step)
            remaining -= step

    def state(self, node: str) -> NodeState:
        rollout = self.fleet.rollout
        assert rollout is not None
        return rollout.updates[node].state

    def alerts(self, alert_type: str) -> List[Dict[str, Any]]:
        return self.agent.alerts_of(alert_type)


@pytest.fixture()
def fleet() -> Fleet:
    return Fleet()


# ================================================================ happy path


def test_a_good_image_rolls_out_one_wave_at_a_time(fleet: Fleet) -> None:
    """The canary is a wave of one, and nobody else is touched until it soaks.

    Two nodes bricked is not twice the information of one, so the first wave is
    always exactly one node -- and the rest of the house keeps its working
    firmware until that node has come back and stayed back.
    """
    rollout = fleet.fleet.update(NEW)
    assert [list(wave) for wave in rollout.waves][0] == ["presence_bed1"]
    assert len(rollout.waves) > 1

    # The canary has the image; nobody else has been touched.
    assert fleet.uploader.calls == [("presence_bed1", "0.2.0")]
    assert fleet.state("presence_bed1") is NodeState.SOAKING
    assert fleet.state("sw_bed1") is NodeState.PENDING

    # It soaks without rebooting, and the next wave goes.
    fleet.advance(fleet.fleet.soak_s + fleet.fleet.tick_s)
    assert fleet.state("presence_bed1") is NodeState.HEALTHY
    assert len(fleet.uploader.calls) > 1

    fleet.advance((fleet.fleet.soak_s + fleet.fleet.tick_s) * 4)
    assert rollout.state is RolloutState.COMPLETE
    assert rollout.failures == 0
    assert rollout.healthy == len(fleet.nodes)
    for node in fleet.nodes.values():
        assert node.version_entity.state == NEW.version


def test_the_hard_to_reach_nodes_go_last(fleet: Fleet) -> None:
    """A presence sensor on a wall is not a DB node behind a panel.

    Ordering is explicit and deterministic so a rollout can be reproduced after
    it goes wrong, and so the two nodes carrying a 3 kW element and a borewell
    pump are the last to be risked.
    """
    rollout = fleet.fleet.plan(NEW)
    order = list(rollout.nodes)
    assert order[0] == "presence_bed1"
    assert order[-1] == "db"


def test_a_node_already_on_the_target_is_not_touched() -> None:
    fleet = Fleet(names=["sw_bed1", "sw_living"])
    fleet.nodes["sw_living"].version_entity.publish(NEW.version)
    rollout = fleet.fleet.plan(NEW)
    assert list(rollout.nodes) == ["sw_bed1"]

    fleet.nodes["sw_bed1"].version_entity.publish(NEW.version)
    with pytest.raises(ValueError, match="already on it"):
        fleet.fleet.plan(NEW)


# ================================================================== rollback


def test_a_node_that_does_not_come_back_is_rolled_back() -> None:
    """The canary takes the image and never returns. Put the old one back.

    This is the failure the whole module exists for. Note what does *not*
    happen: the rest of the house is not updated, and nothing is retried in a
    loop against a node that has already refused to boot once.
    """
    fleet = Fleet(names=["presence_bed1", "sw_bed1", "sw_living"])
    node = fleet.nodes["presence_bed1"]
    node.will_boot = False

    fleet.fleet.update(NEW)
    assert node.uploads == [NEW.version]
    assert fleet.state("presence_bed1") is NodeState.VERIFYING
    assert node.client.connected is False

    # Nothing comes back. The boot timeout expires and the old image goes on.
    fleet.advance(fleet.fleet.boot_timeout_s + fleet.fleet.tick_s)
    assert node.uploads == [NEW.version, OLD.version]
    assert fleet.state("presence_bed1") is NodeState.ROLLED_BACK
    assert node.version_entity.state == OLD.version

    # And it is not tried again.
    fleet.advance(fleet.fleet.boot_timeout_s * 3)
    assert node.uploads == [NEW.version, OLD.version]

    alerts = fleet.alerts("fleet_rollback")
    assert len(alerts) == 1
    assert alerts[0]["tier"] == AlertTier.INFORMATIONAL.value
    assert "0.1.0" in alerts[0]["message"]


def test_a_boot_loop_is_caught_by_the_soak_window() -> None:
    """It reconnects, reports the new version, and looks perfect for 40 seconds.

    A verification that stops at "did it come back" ships this to every house.
    The soak window and the uptime counter are what turn a node that keeps
    reappearing into a node that failed.
    """
    fleet = Fleet(names=["presence_bed1", "sw_bed1"])
    node = fleet.nodes["presence_bed1"]
    node.will_boot_loop = True

    fleet.fleet.update(NEW)
    assert fleet.state("presence_bed1") is NodeState.SOAKING
    assert node.version_entity.state == NEW.version, "it really did come back"

    # It keeps coming back, which is the problem.
    fleet.advance(180.0)
    assert fleet.state("presence_bed1") is NodeState.ROLLED_BACK
    assert node.uploads[-1] == OLD.version
    assert fleet.fleet.rollout is not None
    assert "boot loop" in fleet.fleet.rollout.updates["presence_bed1"].reason


def test_a_node_with_no_previous_image_is_quarantined_loudly() -> None:
    """No image to restore means a site visit, and the family must be told.

    There is nothing clever to do here and nothing honest to say except that
    somebody has to go to the house -- the wall switches on that module have
    stopped working, and the customer will find out one way or another.
    """
    fleet = Fleet(names=["presence_bed1", "sw_bed1"], library={NEW.version: NEW})
    node = fleet.nodes["presence_bed1"]
    node.will_boot = False

    fleet.fleet.update(NEW)
    fleet.advance(fleet.fleet.boot_timeout_s + fleet.fleet.tick_s)

    assert fleet.state("presence_bed1") is NodeState.QUARANTINED
    assert node.uploads == [NEW.version], "nothing was flashed at a dead node twice"
    alerts = fleet.alerts("fleet_node_unreachable")
    assert len(alerts) == 1
    assert alerts[0]["tier"] == AlertTier.SAFETY.value
    assert "wall switches" in alerts[0]["message"]


def test_a_rollback_that_also_fails_is_quarantined() -> None:
    """Safe mode is the first net, not the last one."""
    fleet = Fleet(names=["presence_bed1", "sw_bed1"])
    node = fleet.nodes["presence_bed1"]
    node.will_boot = False

    fleet.fleet.update(NEW)
    # The node is dark. Make the rollback upload fail too.
    node.accepts_upload = False
    fleet.advance(fleet.fleet.boot_timeout_s + fleet.fleet.tick_s)

    assert fleet.state("presence_bed1") is NodeState.QUARANTINED
    assert fleet.alerts("fleet_node_unreachable")[0]["tier"] == AlertTier.SAFETY.value


def test_a_rollback_upload_that_lands_but_does_not_boot_is_quarantined() -> None:
    """The old image goes on and the node still says nothing. Stop, and say so."""
    fleet = Fleet(names=["presence_bed1", "sw_bed1"])
    node = fleet.nodes["presence_bed1"]
    node.will_boot = False
    fleet.fleet.update(NEW)

    # The rollback upload succeeds but the node stays dark: accept the image
    # and do nothing with it.
    node.accept = lambda firmware: node.uploads.append(firmware.version) or True  # type: ignore[assignment]
    fleet.advance(fleet.fleet.boot_timeout_s + fleet.fleet.tick_s)
    assert fleet.state("presence_bed1") is NodeState.ROLLING_BACK
    fleet.advance(fleet.fleet.boot_timeout_s + fleet.fleet.tick_s)
    assert fleet.state("presence_bed1") is NodeState.QUARANTINED


# ============================================================= the halt


def test_the_rollout_halts_after_the_canary_fails() -> None:
    """Having learned the build is bad, carrying on is not a judgement call.

    Every node behind the canary keeps the firmware it had, which is a working
    firmware -- and that, not the rollback, is what keeps a bad Tuesday from
    becoming a hundred site visits.
    """
    fleet = Fleet(names=["presence_bed1", "sw_bed1", "sw_living", "db"])
    fleet.nodes["presence_bed1"].will_boot = False

    rollout = fleet.fleet.update(NEW)
    fleet.advance(fleet.fleet.boot_timeout_s + fleet.fleet.tick_s * 2)

    assert rollout.state is RolloutState.HALTED
    assert rollout.failures == 1
    for name in ("sw_bed1", "sw_living", "db"):
        assert fleet.state(name) is NodeState.SKIPPED
        assert fleet.nodes[name].uploads == []
        assert fleet.nodes[name].version_entity.state == OLD.version

    halted = fleet.alerts("fleet_rollout_halted")
    assert len(halted) == 1
    assert "kept the old image" in halted[0]["message"]

    # Nothing more happens, however long we wait.
    fleet.advance(fleet.fleet.soak_s * 5)
    assert fleet.uploader.calls == [("presence_bed1", "0.2.0"), ("presence_bed1", "0.1.0")]


def test_a_failure_budget_above_zero_tolerates_one() -> None:
    """The default is zero. A multi-site rollout may buy a little tolerance."""
    fleet = Fleet(
        names=["presence_bed1", "sw_bed1", "sw_living"], max_failures=1
    )
    fleet.nodes["presence_bed1"].will_boot = False
    rollout = fleet.fleet.update(NEW)
    fleet.advance(fleet.fleet.boot_timeout_s + fleet.fleet.tick_s * 2)

    assert rollout.state is not RolloutState.HALTED
    assert rollout.failures == 1
    assert fleet.nodes["sw_bed1"].uploads == [NEW.version]


def test_an_upload_that_never_lands_is_a_failure_and_not_a_rollback() -> None:
    """A node that refused the image is still running the old one, untouched."""
    fleet = Fleet(names=["presence_bed1", "sw_bed1"])
    fleet.nodes["presence_bed1"].accepts_upload = False
    rollout = fleet.fleet.update(NEW)

    assert fleet.state("presence_bed1") is NodeState.UPLOAD_FAILED
    assert fleet.nodes["presence_bed1"].uploads == []
    assert fleet.nodes["presence_bed1"].version_entity.state == OLD.version
    assert rollout.failures == 1
    # A failed upload is not a rollback: there is nothing to roll back to.
    assert fleet.alerts("fleet_rollback") == []


# ================================================================== safety


def test_a_node_with_something_moving_is_not_rebooted() -> None:
    """A reboot mid-OTA opens every non-latching contact. Not under a car.

    Deferring costs the rollout a few minutes. The alternative costs somebody a
    bonnet, so the gate node waits until the barrier is at rest.
    """
    fleet = Fleet(names=["gate", "sw_bed1"])
    gate = fleet.nodes["gate"]
    motor = gate.server.add(
        "barrier_motor", "Barrier Motor", EntityKind.SWITCH, state=True
    )
    gate.client.subscribe_states()
    assert "barrier_motor" in DEFAULT_BUSY_ENTITIES

    fleet.fleet.update(NEW)
    assert fleet.state("gate") is NodeState.DEFERRED
    assert gate.uploads == []
    assert fleet.fleet.rollout is not None
    assert "energised" in fleet.fleet.rollout.updates["gate"].reason

    # The car goes through and the barrier comes down.
    motor.publish(False)
    fleet.advance(fleet.fleet.tick_s * 2)
    assert gate.uploads == [NEW.version]


def test_an_offline_node_is_deferred_then_skipped() -> None:
    """A rollout must not stall forever on a node that is simply not there."""
    fleet = Fleet(names=["presence_bed1", "sw_bed1"], max_defers=3)
    fleet.nodes["sw_bed1"].server.drop_all("wifi down")

    fleet.fleet.update(NEW)
    fleet.advance(fleet.fleet.soak_s + fleet.fleet.tick_s * 2)
    assert fleet.state("presence_bed1") is NodeState.HEALTHY
    assert fleet.state("sw_bed1") is NodeState.DEFERRED

    fleet.advance(fleet.fleet.tick_s * 5)
    assert fleet.state("sw_bed1") is NodeState.SKIPPED
    assert fleet.nodes["sw_bed1"].uploads == []


def test_an_unavailable_uptime_is_not_read_as_a_reboot() -> None:
    """A WiFi blink must not roll back the house.

    ``UNAVAILABLE`` raises on ``float()`` rather than converting, and treating
    it as zero would look like a reset every time a node's radio hiccupped --
    which on a Kerala evening is often.
    """
    fleet = Fleet(names=["presence_bed1", "sw_bed1"])
    node = fleet.nodes["presence_bed1"]
    fleet.fleet.update(NEW)
    assert fleet.state("presence_bed1") is NodeState.SOAKING

    node.uptime.publish(UNAVAILABLE)
    fleet.advance(fleet.fleet.tick_s * 2, node_uptime=False)
    assert fleet.state("presence_bed1") is NodeState.SOAKING

    node.uptime.publish(300.0)
    fleet.advance(fleet.fleet.soak_s, node_uptime=False)
    assert fleet.state("presence_bed1") is NodeState.HEALTHY


def test_two_rollouts_at_once_are_refused(fleet: Fleet) -> None:
    fleet.fleet.update(NEW)
    with pytest.raises(RuntimeError, match="already running"):
        fleet.fleet.update(NEW)


def test_an_image_that_fails_its_own_checksum_is_never_offered(
    tmp_path: Any,
) -> None:
    image = tmp_path / "veyviz.bin"
    image.write_bytes(b"not the firmware you think it is")
    bad = Firmware(
        version="0.3.0", device_type="switch4", path=str(image), sha256="0" * 64
    )
    fleet = Fleet(names=["sw_bed1"])
    with pytest.raises(ValueError, match="sha256"):
        fleet.fleet.plan(bad)
    assert fleet.uploader.calls == []
    assert bad.verify() is False

    import hashlib

    good = Firmware(
        version="0.3.0",
        device_type="switch4",
        path=str(image),
        sha256=hashlib.sha256(image.read_bytes()).hexdigest(),
    )
    assert good.verify() is True
    assert fleet.fleet.plan(good).nodes == ("sw_bed1",)


def test_a_wrong_device_type_is_never_flashed() -> None:
    """An image for the wrong node type is a brick, so the type is checked."""
    fleet = Fleet(names=["sw_bed1", "presence_bed1"])
    fleet.nodes["presence_bed1"].type_entity.publish("presence")
    fleet.nodes["presence_bed1"].client.subscribe_states()
    rollout = fleet.fleet.plan(NEW)
    assert list(rollout.nodes) == ["sw_bed1"]


def test_a_hub_with_no_uploader_reports_rather_than_pretends() -> None:
    fleet = Fleet(names=["sw_bed1"], uploader=None)
    rollout = fleet.fleet.update(NEW)
    assert fleet.state("sw_bed1") is NodeState.UPLOAD_FAILED
    assert "no uploader" in rollout.updates["sw_bed1"].reason


# ================================================================= reporting


def test_every_step_is_written_to_the_event_log() -> None:
    fleet = Fleet(names=["presence_bed1", "sw_bed1"])
    fleet.nodes["presence_bed1"].will_boot = False
    fleet.fleet.update(NEW)
    fleet.advance(fleet.fleet.boot_timeout_s + fleet.fleet.tick_s * 2)

    kinds = [event["kind"] for event in fleet.store.events()]
    for expected in (
        "fleet.rollout_started",
        "fleet.uploaded",
        "fleet.boot_failed",
        "fleet.rollback_started",
        "fleet.rolled_back",
        "fleet.rollout_halted",
    ):
        assert expected in kinds, f"{expected} was never logged"


def test_snapshot_describes_the_fleet(fleet: Fleet) -> None:
    idle = fleet.fleet.snapshot()
    assert idle["rollout"] is None
    assert idle["versions"]["sw_bed1"] == OLD.version
    assert sorted(idle["library"]) == ["0.1.0", "0.2.0"]

    fleet.fleet.update(NEW)
    running = fleet.fleet.snapshot()
    assert running["rollout"]["state"] == RolloutState.RUNNING.value
    assert running["rollout"]["waves"][0] == ["presence_bed1"]
    assert fleet.fleet.node_states()["presence_bed1"] == NodeState.SOAKING.value


def test_a_finished_rollout_is_kept_in_history(fleet: Fleet) -> None:
    fleet.fleet.update(NEW)
    fleet.advance((fleet.fleet.soak_s + fleet.fleet.tick_s) * 6)
    assert fleet.fleet.rollout is not None
    assert fleet.fleet.rollout.state is RolloutState.COMPLETE
    assert len(fleet.fleet.history) == 1
    assert fleet.fleet.history[0]["firmware"]["version"] == NEW.version


# ================================================================== uploader


def test_the_esphome_uploader_maps_names_to_configs(tmp_path: Any) -> None:
    """``sw_bed1`` on the hub is ``sw-bed1.yaml`` in ``firmware/devices``."""
    uploader = EsphomeOtaUploader(str(tmp_path))
    assert uploader.config_for("sw_bed1").name == "sw-bed1.yaml"
    assert uploader.config_for("presence_living").name == "presence-living.yaml"

    named = EsphomeOtaUploader(str(tmp_path), device_for={"db": "db-main"})
    assert named.config_for("db").name == "db-main.yaml"

    # A missing toolchain or a missing config is an upload failure with a
    # sentence an engineer can act on, not a traceback.
    missing = EsphomeOtaUploader(str(tmp_path), binary="definitely-not-esphome")
    with pytest.raises(UploadError, match="not on PATH"):
        missing.upload("sw_bed1", NEW)

    present = EsphomeOtaUploader(str(tmp_path), binary="/bin/true")
    with pytest.raises(UploadError, match="no ESPHome config"):
        present.upload("sw_bed1", NEW)

    # With a config in place the subprocess is really run: /bin/true stands in
    # for a working toolchain and /bin/false for one that refused the image.
    (tmp_path / "sw-bed1.yaml").write_text("# a device config\n", encoding="utf-8")
    assert present.upload("sw_bed1", NEW) is True
    failing = EsphomeOtaUploader(str(tmp_path), binary="/bin/false")
    with pytest.raises(UploadError, match="failed"):
        failing.upload("sw_bed1", NEW)


# =================================================================== hygiene


def test_fleet_does_not_import_sim() -> None:
    with open(fleet_module.__file__, encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert not any(a.name.split(".")[0] == "sim" for a in node.names)
        if isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] != "sim"


def test_fleet_reads_no_wall_clock() -> None:
    """Every deadline is measured on the injected clock, or a soak test is a wait."""
    with open(fleet_module.__file__, encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    banned = {
        ("datetime", "now"),
        ("datetime", "utcnow"),
        ("time", "sleep"),
        ("time", "time"),
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            value = node.func.value
            if isinstance(value, ast.Name):
                assert (value.id, node.func.attr) not in banned


def test_fleet_never_actuates_a_load() -> None:
    """OTA orchestration has no business switching anything in the house.

    It reads three diagnostic entities and pushes images. A module that could
    switch a relay while it was rebooting nodes would be a module that could
    leave a geyser on in an empty house because a rollout went sideways.
    """
    with open(fleet_module.__file__, encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in ("command", "send_command", "switch_command"), (
                f"fleet.py references .{node.attr} on line {node.lineno}"
            )
