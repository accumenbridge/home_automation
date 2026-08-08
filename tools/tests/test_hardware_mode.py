"""The simulated-to-real switch, tested for everything except the wire.

WHAT THESE TESTS PROVE, AND WHAT THEY DELIBERATELY DO NOT
---------------------------------------------------------
There is no hardware here, and nothing below pretends there is. No fixture
listens on port 6053 so that a "device reachable" line can go green; a check
that would need a board says SKIP and the test asserts that it says so.

What is proven without a house:

* **The switch is configuration, not code.** ``test_flipping_the_mode_writes_no
  _source_file`` fingerprints every ``.py``, ``.sh`` and ``.yaml`` under
  ``sim/``, ``hub/``, ``tools/``, ``cloud/`` and ``firmware/``, flips the mode to
  real, back to simulated and to real again, and demands the same digest. That
  is the project's central claim and this is its evidence.
* **The hub cannot tell the two apart.** ``test_the_hub_attaches_to_the_real
  _transport`` builds a real ``VeyvizAgent`` from the reference survey and
  attaches it to :class:`RealDeviceClient` objects, which is the production path
  with only the socket replaced. The agent enumerates entities, receives pushed
  states and commands a relay through the same three methods it uses under the
  harness.
* **Every entity name the hub uses exists on the node.** Checked against the
  simulator's manifest, which ``tools/entity_diff.py`` separately proves equals
  the compiled firmware's.
* **A missing device is named.** Not raised as a traceback, not summarised as
  "unreachable": device, node, address and which of resolve/refuse/timeout
  happened.

What is **not** proven, anywhere in this file: that ``aioesphomeapi`` speaks to
an ESP32-C3 correctly. The fake below has the shapes of that library's entity
info, state and command objects, and it tests the translation between them and
the hub's client surface. The protocol underneath is untested here and untested
in this repository; it is Home Assistant's library and first contact is a
commissioning step. ``docs/hardware-switch.md`` §6 is the list of what to do
with the first real board, and §7 is the honest inventory of this gap.
"""

from __future__ import annotations

import base64
import socket
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, List

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
for extra in (str(REPO), str(REPO / "tools"), str(REPO / "hub")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import hardware_mode as hm  # noqa: E402
from sim.esphome_api import UNAVAILABLE, APIClient, EntityKind  # noqa: E402
from sim.world.house import load_house  # noqa: E402

IST = timezone(timedelta(hours=5, minutes=30), name="IST")
FIXED_START = datetime(2026, 6, 1, 6, 0, tzinfo=IST)


# --------------------------------------------------------------- the fake API
#
# Shaped after aioesphomeapi, class names included: hardware_mode derives an
# entity's domain from the info class name (SensorInfo -> sensor), exactly as
# the real library names them, so the fakes have to carry the real names or the
# test would be exercising a different mapping than production does.


class _Info:
    def __init__(self, object_id: str, key: int, name: str = "") -> None:
        self.object_id = object_id
        self.key = key
        self.name = name or object_id


class SensorInfo(_Info):
    pass


class BinarySensorInfo(_Info):
    pass


class TextSensorInfo(_Info):
    pass


class SwitchInfo(_Info):
    pass


class ButtonInfo(_Info):
    pass


class _State:
    def __init__(self, key: int, state: Any, missing_state: bool = False) -> None:
        self.key = key
        self.state = state
        self.missing_state = missing_state


class FakeAPI:
    """One fake node. Records what was commanded; pushes what it is told to."""

    #: Every instance built, so a test can find the one for a device.
    built: List["FakeAPI"] = []

    def __init__(self, address, port, password, **kwargs) -> None:
        self.address = address
        self.port = port
        self.noise_psk = kwargs.get("noise_psk")
        self.expected_name = kwargs.get("expected_name")
        self.entities: List[_Info] = [
            SwitchInfo("relay1", 1, "Relay1"),
            SwitchInfo("hold1", 2, "Hold1"),
            SensorInfo("meter_power", 3, "Meter Power"),
            BinarySensorInfo("wall1", 4, "Wall1"),
            TextSensorInfo("device_type", 5, "Device Type"),
            ButtonInfo("restart", 6, "Restart"),
        ]
        self.commands: List[tuple] = []
        self.connected = False
        self._on_state = None
        self._on_stop = None
        self.connect_error: Exception | None = None
        FakeAPI.built.append(self)

    # -- lifecycle ---------------------------------------------------------
    async def connect(self, login: bool = False, on_stop=None) -> None:
        if self.connect_error is not None:
            raise self.connect_error
        self.connected = True
        self._on_stop = on_stop

    async def disconnect(self, force: bool = False) -> None:
        self.connected = False

    async def list_entities_services(self):
        return list(self.entities), []

    def subscribe_states(self, on_state) -> None:
        self._on_state = on_state

    # -- commands ----------------------------------------------------------
    def switch_command(self, key: int, state: bool, device_id: int = 0) -> None:
        self.commands.append(("switch", key, state))

    def button_command(self, key: int, device_id: int = 0) -> None:
        self.commands.append(("button", key))

    # -- what the device does to us ---------------------------------------
    def push(self, key: int, state: Any, missing_state: bool = False) -> None:
        assert self._on_state is not None, "nothing subscribed"
        self._on_state(_State(key, state, missing_state))


@pytest.fixture(autouse=True)
def _fresh_fakes():
    FakeAPI.built = []
    yield
    FakeAPI.built = []


@pytest.fixture
def survey():
    return load_house("default")


@pytest.fixture
def bindings(survey):
    bound, problems = hm.bind_devices(survey)
    assert problems == []
    return bound


@pytest.fixture
def site_file(tmp_path, monkeypatch):
    """A site file well away from the repository's own."""
    path = tmp_path / "site.yaml"
    monkeypatch.setenv("VEYVIZ_SITE_CONFIG", str(path))
    monkeypatch.delenv("VEYVIZ_TRANSPORT", raising=False)
    return path


def real_client(binding: hm.NodeBinding, **kwargs: Any) -> hm.RealDeviceClient:
    client = hm.RealDeviceClient(binding, api_factory=FakeAPI, **kwargs)
    client.connect()
    return client


# ------------------------------------------------------------------- the mode


def test_the_default_is_simulated_because_a_guess_would_command_a_house(site_file):
    choice = hm.resolve_mode(site=hm.load_site_file(), env={})
    assert choice.mode == hm.SIMULATED
    assert "default" in choice.source


def test_mode_precedence_is_cli_env_site_survey(site_file):
    survey = {"hub": {"transport": "real"}}
    assert hm.resolve_mode(survey=survey, env={}).mode == hm.REAL
    site = {"transport": "simulated"}
    assert hm.resolve_mode(site=site, survey=survey, env={}).mode == hm.SIMULATED
    env = {"VEYVIZ_TRANSPORT": "real"}
    assert hm.resolve_mode(site=site, survey=survey, env=env).mode == hm.REAL
    choice = hm.resolve_mode(mode="simulated", site=site, survey=survey, env=env)
    assert choice.mode == hm.SIMULATED and choice.source == "--mode"


def test_an_unknown_transport_is_refused_by_name(site_file):
    with pytest.raises(hm.HardwareModeError) as excinfo:
        hm.resolve_mode(site={"transport": "hardware"}, env={})
    assert "'hardware'" in str(excinfo.value)
    assert "simulated" in str(excinfo.value) and "real" in str(excinfo.value)


def test_enable_and_disable_round_trip_and_keep_the_installers_addresses(site_file):
    site_file.write_text("nodes:\n  sw_living:\n    address: 192.168.1.41\n")
    path, previous = hm.write_mode(hm.REAL)
    assert path == site_file and previous == ""
    assert hm.load_site_file()["transport"] == hm.REAL
    _path, previous = hm.write_mode(hm.SIMULATED)
    assert previous == hm.REAL
    site = hm.load_site_file()
    assert site["transport"] == hm.SIMULATED
    # The address the installer typed at the DB survives the round trip; a
    # commissioning that had to be retyped after one disable is one nobody does.
    assert site["nodes"]["sw_living"]["address"] == "192.168.1.41"


def test_a_site_file_address_override_reaches_the_binding(survey, site_file):
    site = {"nodes": {"sw_living": {"address": "192.168.1.41", "port": 6054}}}
    bound, problems = hm.bind_devices(survey, site=site)
    assert problems == []
    living = next(b for b in bound if b.device == "sw_living")
    assert living.endpoint == "192.168.1.41:6054"
    # Everything else still goes to the name the node advertises.
    assert next(b for b in bound if b.device == "db").address == "veyviz-db-main.local"


# ---------------------------------------------------- the deliverable itself


def test_flipping_the_mode_writes_no_source_file(site_file):
    """The claim the whole Phase 1 harness exists to make good."""
    before = hm.source_fingerprint()
    assert before.files > 100, "the fingerprint is not seeing the tree"

    hm.write_mode(hm.REAL)
    assert hm.resolve_mode(site=hm.load_site_file(), env={}).mode == hm.REAL
    hm.write_mode(hm.SIMULATED)
    hm.write_mode(hm.REAL)

    after = hm.source_fingerprint()
    assert after == before


def test_the_fingerprint_would_notice(tmp_path, monkeypatch):
    """A digest that cannot change is not evidence of anything."""
    before = hm.source_fingerprint()
    scratch = REPO / "tools" / "_fingerprint_probe.py"
    scratch.write_text("# temporary\n")
    try:
        assert hm.source_fingerprint() != before
    finally:
        scratch.unlink()
    assert hm.source_fingerprint() == before


def test_every_device_flips_and_nothing_else_moves(bindings):
    simulated = hm.plan(hm.SIMULATED, bindings)
    real = hm.plan(hm.REAL, bindings)
    assert [p.device for p in simulated] == [p.device for p in real]
    assert [p.device_type for p in simulated] == [p.device_type for p in real]
    assert all(p.transport == "sim.esphome_api.APIClient" for p in simulated)
    assert all(p.transport.endswith("RealDeviceClient") for p in real)
    assert len(real) == 6


def test_the_switch_check_can_fail(bindings):
    """The mutation the check exists to catch, made by hand."""
    assert hm.check_switch_is_config_only(bindings).status == "PASS"
    assert hm.check_switch_is_config_only([]).status == "FAIL"


def test_build_clients_simulated_hands_over_the_harness_clients():
    clients = hm.build_clients(hm.SIMULATED, [], house_name="default")
    assert sorted(clients) == [
        "db",
        "presence_bed1",
        "presence_living",
        "sw_bed1",
        "sw_living",
        "utility",
    ]
    assert all(isinstance(c, APIClient) for c in clients.values())
    assert clients["db"].connected


def test_build_clients_real_hands_over_the_real_transport(bindings):
    clients = hm.build_clients(
        hm.REAL, bindings, encryption_key="k", connect=False, api_factory=FakeAPI
    )
    assert sorted(clients) == sorted(b.device for b in bindings)
    assert all(isinstance(c, hm.RealDeviceClient) for c in clients.values())
    # connect=False means exactly that: nothing was dialled.
    assert FakeAPI.built == []


def test_a_house_with_no_scenario_is_named_not_guessed():
    with pytest.raises(hm.HardwareModeError) as excinfo:
        hm.build_clients(hm.SIMULATED, [], house_name="no-such-house")
    assert "no-such-house" in str(excinfo.value)


# ------------------------------------------------- the hub, on the real client


def test_the_hub_attaches_to_the_real_transport(survey, bindings):
    """The production path, with only the socket replaced.

    If this passes, the hub's ``attach`` is genuinely transport-agnostic: it
    enumerated a device it has never seen before, took a pushed reading through
    its own fan-out, and switched a relay -- through the three methods it uses
    under the harness, on an object the simulator did not build.
    """
    from veyviz_agent.site import build_agent
    from sim.clock import VirtualClock

    clients = {
        b.device: real_client(b) for b in bindings if b.device_type == "switch4"
    }
    agent = build_agent(survey, site="default", clock=VirtualClock(start=FIXED_START))
    agent.attach(None, clients)

    assert agent.entities["sw_living.relay1"] == "switch"
    assert agent.entities["sw_living.wall1"] == "binary_sensor"

    node = FakeAPI.built[0]
    node.push(3, 812.5)
    assert agent.state_of("sw_living.meter_power") == 812.5

    agent.command("sw_living.relay1", state=True)
    assert ("switch", 1, True) in node.commands
    agent.detach()


# ------------------------------------------------------------ entity names


def test_every_entity_the_hub_names_exists_on_the_node(survey, bindings):
    config = hm.commissioned_config(survey, "default")
    result = hm.check_entities(config, bindings)
    # The reference house resolves clean. It did not always: the commissioned
    # config used to name `db.hold1` for the geyser, and a DB module has no
    # wall-switch inputs. That is fixed in hub/veyviz_agent/site.py -- a hold is
    # named only for a channel the survey says has a wall plate -- and
    # hub/tests/test_integration.py holds it fixed from the hub's side.
    assert result.status == "PASS", result.lines
    assert not result.lines, result.lines


def test_a_hold_that_names_nothing_says_what_actually_happens(survey, bindings):
    """The consequence, stated the way the hub really behaves.

    ``RuleEngine.is_held()`` answers *not held* for an entity no node published,
    and ``Guardian._held()`` delegates to it. So a hold reference that resolves
    to nothing does not freeze the load -- it automates unheld, and the
    customer's hold cannot stop it. The line has to say that: an installer sent
    looking for a load that "never comes on" is looking for the wrong symptom.
    """
    config = dict(hm.commissioned_config(survey, "default"))
    config["loads"] = dict(config["loads"])
    config["loads"]["geyser"] = dict(config["loads"]["geyser"], hold_entity="db.hold1")

    references, _devices = hm.entity_references(config)
    advisory = {r.key for r in references if r.advisory}
    assert "db.hold1" in advisory, "nothing automates the geyser, so nothing reads it"

    result = hm.check_entities(config, bindings)
    assert result.status == "WARN"
    assert len(result.lines) == 1 and "db.hold1" in result.lines[0]
    assert "cannot stop it" in result.lines[0], result.lines
    assert "never be automated" not in result.lines[0], (
        "the hub does not treat an unpublished hold as held -- see "
        "RuleEngine.is_held and hub/tests/test_rules.py::"
        "test_a_channel_with_no_hold_entity_is_not_blocked_by_a_phantom_one"
    )

    # It stops being advisory the moment somebody automates that load: the hub
    # is then switching a channel whose hold names nothing.
    automated = dict(config)
    automated["rules"] = {"automate": ["geyser"]}
    references, _devices = hm.entity_references(automated)
    assert not [r for r in references if r.key == "db.hold1" and r.advisory]
    failed = hm.check_entities(automated, bindings)
    assert failed.status == "FAIL"
    assert any("cannot stop it" in line for line in failed.lines), failed.lines


def test_a_renamed_entity_is_caught_and_named(survey, bindings):
    config = dict(hm.commissioned_config(survey, "default"))
    config["energy"] = dict(config["energy"])
    config["energy"]["grid_voltage_entity"] = "db.grid_volts"
    result = hm.check_entities(config, bindings)
    assert result.status == "FAIL"
    assert any("db.grid_volts" in line for line in result.lines)


def test_a_circuit_needs_its_current_entity(survey, bindings):
    config = dict(hm.commissioned_config(survey, "default"))
    config["energy"] = dict(config["energy"])
    config["energy"]["main_circuit"] = "db.meter_z"
    result = hm.check_entities(config, bindings)
    assert result.status == "FAIL"
    assert any("meter_z_current" in line for line in result.lines)


def test_a_node_the_config_names_must_be_in_the_house(survey, bindings):
    config = dict(hm.commissioned_config(survey, "default"))
    config["presence"] = {"zones": {"living": {"device": "presence_attic"}}}
    result = hm.check_entities(config, bindings)
    assert result.status == "FAIL"
    assert any("presence_attic" in line for line in result.lines)


def test_the_manifest_source_is_named_in_the_summary(survey, bindings):
    config = hm.commissioned_config(survey, "default")
    assert "simulator" in hm.check_entities(config, bindings).summary


# -------------------------------------------------------------- credentials


def test_the_repositorys_template_key_is_refused_on_a_real_site(monkeypatch):
    monkeypatch.delenv("VEYVIZ_API_KEY", raising=False)
    credential = hm.resolve_credential()
    assert credential is not None
    assert credential.template, "the checked-in secrets are the example ones"
    assert hm.check_credentials(credential, hm.REAL).status == "FAIL"
    # ...and only a warning on a bench, where there is no customer to expose.
    assert hm.check_credentials(credential, hm.SIMULATED).status == "WARN"


def test_a_real_key_resolves_and_is_never_printed(monkeypatch):
    # Not bytes(range(32)) -- that is exactly the example key, which is
    # the joke the template check exists to refuse.
    key = base64.b64encode(bytes(range(100, 132))).decode()
    monkeypatch.setenv("VEYVIZ_API_KEY", key)
    credential = hm.resolve_credential()
    assert credential.source == "VEYVIZ_API_KEY"
    assert credential.usable
    result = hm.check_credentials(credential, hm.REAL)
    assert result.status == "PASS"
    assert key not in "\n".join([result.summary] + result.lines)
    assert credential.fingerprint in "\n".join(result.lines)


def test_a_key_that_is_not_32_bytes_is_refused(monkeypatch):
    monkeypatch.setenv("VEYVIZ_API_KEY", "c2hvcnQ=")
    result = hm.check_credentials(hm.resolve_credential(), hm.REAL)
    assert result.status == "FAIL"
    assert "32 bytes" in result.summary


def test_bench_downgrades_the_template_key_and_nothing_else(monkeypatch):
    monkeypatch.delenv("VEYVIZ_API_KEY", raising=False)
    credential = hm.resolve_credential()
    assert hm.check_credentials(credential, hm.REAL, bench=True).status == "WARN"
    # A short key is malformed rather than public, so --bench does not excuse it.
    monkeypatch.setenv("VEYVIZ_API_KEY", "c2hvcnQ=")
    assert hm.check_credentials(hm.resolve_credential(), hm.REAL, bench=True).status == "FAIL"


def test_no_key_at_all_is_a_failure_in_real_mode_only(monkeypatch):
    assert hm.check_credentials(None, hm.REAL).status == "FAIL"
    assert hm.check_credentials(None, hm.SIMULATED).status == "WARN"


# ------------------------------------------------------------- reachability


def test_a_node_that_is_not_there_is_named_not_stack_traced():
    binding = hm.NodeBinding(
        device="utility",
        device_type="utility",
        firmware="utility-pump",
        node="veyviz-utility-pump",
        address="veyviz-utility-pump.invalid",
    )
    result = hm.check_reachability([binding], hm.REAL, offline=False, timeout=0.5)
    assert result.status == "FAIL"
    line = result.lines[0]
    assert "utility" in line and "veyviz-utility-pump" in line
    assert ":6053" in line
    assert "does not resolve" in line


def test_a_port_with_nothing_listening_says_so():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    binding = hm.NodeBinding(
        device="db",
        device_type="db_module",
        firmware="db-main",
        node="veyviz-db-main",
        address="127.0.0.1",
        port=port,
    )
    result = hm.check_reachability([binding], hm.REAL, offline=False, timeout=0.5)
    assert result.status == "FAIL"
    assert "db" in result.lines[0]


def test_the_probe_reports_success_only_when_something_answers():
    """The PASS branch of the probe, over loopback.

    This proves the socket code can succeed. It proves nothing about a device:
    what answers below is a listening socket in this process, which is exactly
    why :func:`check_reachability`'s PASS wording claims only that the node
    answered on tcp/6053 and the epilogue still says a relay was never
    commanded.
    """
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        binding = hm.NodeBinding(
            device="sw_living",
            device_type="switch4",
            firmware="sw-living",
            node="veyviz-sw-living",
            address="127.0.0.1",
            port=port,
        )
        assert hm.probe("127.0.0.1", port, timeout=1.0) is None
        result = hm.check_reachability([binding], hm.REAL, offline=False, timeout=1.0)
    assert result.status == "PASS"
    assert "answered" in result.lines[0]


def test_offline_skips_loudly_rather_than_passing_quietly(bindings):
    result = hm.check_reachability(bindings, hm.REAL, offline=True)
    assert result.status == "SKIP"
    assert "is evidence" in result.summary


def test_simulated_mode_does_not_dial_anything(bindings):
    result = hm.check_reachability(bindings, hm.SIMULATED, offline=False)
    assert result.status == "SKIP"


# --------------------------------------------------------- the real transport


def test_an_unreachable_node_names_the_device_and_the_address(bindings):
    binding = bindings[0]
    client = hm.RealDeviceClient(binding, api_factory=FakeAPI)

    def _refuses(*args, **kwargs):
        node = FakeAPI(*args, **kwargs)
        node.connect_error = OSError("No route to host")
        return node

    client._api_factory = _refuses
    with pytest.raises(hm.HardwareModeError) as excinfo:
        client.connect()
    message = str(excinfo.value)
    assert binding.device in message
    assert binding.node in message
    assert binding.endpoint in message
    assert "No route to host" in message


def test_the_connection_is_pinned_to_the_node_it_was_told_to_expect(bindings):
    binding = next(b for b in bindings if b.device == "db")
    real_client(binding, encryption_key="site-key")
    node = FakeAPI.built[-1]
    assert node.expected_name == "veyviz-db-main"
    assert node.address == "veyviz-db-main.local"
    assert node.port == 6053
    assert node.noise_psk == "site-key"


def test_unknown_reads_as_the_same_sentinel_object_as_the_simulator(bindings):
    client = real_client(bindings[0])
    assert client.state_of("nothing_like_this") is UNAVAILABLE
    # Both transports must agree on the *identity* of "I do not know", or a hub
    # module behaves one way under test and another on site.
    harness_clients = hm.build_clients(hm.SIMULATED, [], house_name="default")
    assert harness_clients["db"].state_of("nothing_like_this") is UNAVAILABLE


def test_a_missing_state_is_unavailable_and_never_zero(bindings):
    client = real_client(bindings[0])
    node = FakeAPI.built[-1]
    node.push(3, 0.0, missing_state=True)
    assert client.state_of("meter_power") is UNAVAILABLE
    node.push(3, float("nan"))
    assert client.state_of("meter_power") is UNAVAILABLE
    node.push(3, 240.0)
    assert client.state_of("meter_power") == 240.0


def test_a_drop_invalidates_every_cached_reading(bindings):
    client = real_client(bindings[0])
    node = FakeAPI.built[-1]
    node.push(3, 240.0)
    node.push(1, True)
    assert client.state_of("relay1") is True

    client._on_dropped("radio down")

    assert client.connected is False
    assert client.state_of("meter_power") is UNAVAILABLE
    assert client.state_of("relay1") is UNAVAILABLE
    assert client.drop_count == 1


def test_entities_are_enumerated_in_the_shape_the_agent_reads(bindings):
    client = real_client(bindings[0])
    kinds = {e["object_id"]: e["kind"] for e in client.list_entities()}
    assert kinds["relay1"] == EntityKind.SWITCH.value
    assert kinds["wall1"] == EntityKind.BINARY_SENSOR.value
    assert kinds["device_type"] == EntityKind.TEXT_SENSOR.value
    assert kinds["meter_power"] == EntityKind.SENSOR.value
    assert kinds["restart"] == EntityKind.BUTTON.value


def test_a_command_goes_out_on_its_own_domains_call(bindings):
    client = real_client(bindings[0])
    node = FakeAPI.built[-1]
    client.switch_command("relay1", True)
    client.send_command("restart")
    assert node.commands == [("switch", 1, True), ("button", 6)]


def test_commanding_an_entity_the_node_does_not_have_says_which_it_has(bindings):
    client = real_client(bindings[0])
    with pytest.raises(hm.HardwareModeError) as excinfo:
        client.switch_command("relay9", True)
    assert "relay9" in str(excinfo.value)
    assert "relay1" in str(excinfo.value)
    assert bindings[0].device in str(excinfo.value)


def test_commanding_a_sensor_is_refused(bindings):
    client = real_client(bindings[0])
    with pytest.raises(hm.HardwareModeError) as excinfo:
        client.send_command("meter_power", state=1.0)
    assert "takes no commands" in str(excinfo.value)


def test_a_command_is_never_queued_for_a_dead_link(bindings):
    """A light that switches itself on when the network returns is worse than
    one that never switched."""
    client = real_client(bindings[0])
    client._on_dropped("link down")
    with pytest.raises(hm.HardwareModeError) as excinfo:
        client.switch_command("relay1", True)
    assert "not connected" in str(excinfo.value)


def test_the_domain_names_match_the_library_this_will_run_against():
    """``SensorInfo`` -> ``sensor``, for every domain a Veyviz node publishes.

    The names on the left are aioesphomeapi's, transcribed. The values on the
    right are the simulator's ``EntityKind``. The two have to agree or a real
    switch would arrive at the hub as a domain it has no command for.
    """

    class _Fake:
        pass

    for class_name, kind in (
        ("SensorInfo", EntityKind.SENSOR),
        ("BinarySensorInfo", EntityKind.BINARY_SENSOR),
        ("TextSensorInfo", EntityKind.TEXT_SENSOR),
        ("SwitchInfo", EntityKind.SWITCH),
        ("ButtonInfo", EntityKind.BUTTON),
        ("NumberInfo", EntityKind.NUMBER),
        ("SelectInfo", EntityKind.SELECT),
        ("LightInfo", EntityKind.LIGHT),
        ("ClimateInfo", EntityKind.CLIMATE),
        ("LockInfo", EntityKind.LOCK),
        ("CoverInfo", EntityKind.COVER),
        ("ValveInfo", EntityKind.VALVE),
    ):
        info = type(class_name, (_Fake,), {})()
        assert hm._kind_of(info) == kind.value


def test_the_transcribed_class_names_are_the_librarys():
    """Skipped where aioesphomeapi is absent -- which is most benches."""
    aioesphomeapi = pytest.importorskip("aioesphomeapi")
    for class_name in ("SensorInfo", "BinarySensorInfo", "SwitchInfo", "ButtonInfo"):
        assert hasattr(aioesphomeapi, class_name), class_name


# ---------------------------------------------------------------- bindings


def test_every_firmware_config_declares_the_hostname_it_answers_to():
    nodes = hm.firmware_nodes()
    assert nodes["sw-living"] == "veyviz-sw-living"
    assert nodes["db-main"] == "veyviz-db-main"
    assert nodes["utility-pump"] == "veyviz-utility-pump"
    assert len(nodes) == 7


def test_a_device_with_no_firmware_is_named_rather_than_dropped(survey):
    house = dict(survey)
    house["devices"] = dict(house["devices"])
    house["devices"]["irrigation"] = {"type": "valve_bank", "room": "outdoor"}
    bound, problems = hm.bind_devices(house)
    assert len(bound) == 6
    assert len(problems) == 1
    assert "irrigation" in problems[0] and "valve_bank" in problems[0]
    assert hm.check_bindings(bound, problems).status == "FAIL"


def test_two_candidates_and_no_name_match_is_a_question_not_a_guess(survey):
    house = dict(survey)
    house["devices"] = {"sw_attic": dict(house["devices"]["sw_living"])}
    _bound, problems = hm.bind_devices(house)
    assert len(problems) == 1
    assert "sw-living" in problems[0] and "sw-bed1" in problems[0]


# -------------------------------------------------------------------- the CLI


def test_a_bare_invocation_reports_status(capsys, site_file):
    """No subcommand is a question, and the answer is which mode is selected."""
    assert hm.main([]) == 0
    assert "transport" in capsys.readouterr().out


def test_status_says_which_source_chose_the_mode(capsys, site_file):
    assert hm.main(["status", "--site-file", str(site_file)]) == 0
    out = capsys.readouterr().out
    assert "simulated" in out and "site file" in out

    hm.write_mode(hm.REAL, site_file)
    assert hm.main(["status", "--site-file", str(site_file)]) == 0
    out = capsys.readouterr().out
    assert "real" in out and str(site_file.name) in out


def test_enable_writes_the_mode_and_then_refuses_to_bless_the_bench(capsys, site_file):
    code = hm.main(["enable", "--site-file", str(site_file), "--offline"])
    out = capsys.readouterr().out
    assert hm.load_site_file(site_file)["transport"] == hm.REAL
    # The mode flipped; the preflight then failed on this bench, because the
    # checked-in key is the template one and no site key is set. That is the
    # right answer and the tool says so rather than exiting 0.
    assert code == 1
    assert "NOT proven" in out
    assert "preflight FAILED" in out


def test_disable_goes_back_and_says_nothing_else_changed(capsys, site_file):
    hm.write_mode(hm.REAL, site_file)
    before = hm.source_fingerprint()
    assert hm.main(["disable", "--site-file", str(site_file)]) == 0
    out = capsys.readouterr().out
    assert "simulated" in out
    assert hm.source_fingerprint() == before


def test_a_bad_survey_path_is_one_line_not_a_traceback(capsys, site_file):
    code = hm.main(["check", "--survey", "/nowhere/survey.yaml", "--offline"])
    assert code == 1
    err = capsys.readouterr().err
    assert err.startswith("hardware-mode: ")
    assert "Traceback" not in err


def test_devices_lists_the_binding_table(capsys, site_file):
    assert hm.main(["devices", "--mode", "real"]) == 0
    out = capsys.readouterr().out
    assert "veyviz-sw-living.local:6053" in out
    assert "RealDeviceClient" in out


def test_check_in_simulated_mode_passes_on_this_repository(capsys, site_file):
    assert hm.main(["check", "--offline"]) == 0
    out = capsys.readouterr().out
    assert "PASS   switch" in out
    assert "SKIP   reachability" in out


def test_the_epilogue_never_promotes_a_warning_into_a_proof(capsys):
    report = hm.Report(mode=hm.REAL)
    report.add(hm.CheckResult("mode", "PASS", "real"))
    report.add(hm.CheckResult("entities", "WARN", "26 of 27 resolve"))
    report.add(hm.CheckResult("reachability", "SKIP", "--offline"))
    hm.epilogue(report)
    out = capsys.readouterr().out
    proven, _, unproven = out.partition("NOT proven:")
    assert "the configuration selects the real transport" in proven
    assert "entities" not in proven
    assert "entities" in unproven and "reachability" in unproven
    # And the one sentence that is true of every run without a commissioning.
    assert "that a relay closed" in unproven


def test_check_expecting_real_fails_when_the_config_says_simulated(capsys, site_file):
    report = hm.preflight(mode=hm.SIMULATED, expect=hm.REAL, offline=True)
    mode_check = next(c for c in report.checks if c.name == "mode")
    assert mode_check.status == "FAIL"
    assert "enable" in "\n".join(mode_check.lines)
