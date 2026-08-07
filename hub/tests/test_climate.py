"""Tests for :mod:`veyviz_agent.climate`.

Three of these are named in the Phase 3 contract and all three are the same
Phase 1 scenario seen from the hub's side:

* :func:`test_ir_retries_when_power_does_not_change` -- ``ac_ir_command_lost``
  exactly: a valid "power off" through a blocked line of sight, an AC that keeps
  drawing 1225 W, and not one entity anywhere reporting a problem.
* :func:`test_notifies_after_three_failures` -- the budget runs out and the
  silence stops being survivable.
* :func:`test_precool_start_time_from_model` -- *"to reach 25 C by 22:00, start
  at 21:34."*

Two properties are worth stating about how they are written.

**The thermal tests generate their data from a known physics and then check the
regression found it.** A test that fitted a model and asserted the model's own
prediction would prove only that arithmetic is deterministic. Here the synthetic
room has a chosen ``k`` and ``c``, the fit has to recover them, and the pre-cool
answer is then confirmed by running the *generating* equation forward from the
predicted start time and checking the room really is at 25 C when it said it
would be. That is an independent check: the model can only pass by being right
about the physics rather than about itself.

**The Coolix encoder is round-tripped through the simulator's decoder.** The hub
may not import ``sim``, so the packing in ``climate.py`` is transcribed from the
node's API action. A transcription that nothing checks is a transcription that
rots, so :func:`test_coolix_words_round_trip_through_the_device_decoder` imports
the simulator -- which tests are allowed to do and production modules are not --
and proves the two halves of the wire still agree.

No test reads wall time. :class:`FakeClock` is a discrete-event scheduler over an
explicit epoch, which is why a forty-five second retry sequence costs three
callbacks rather than forty-five seconds.
"""

from __future__ import annotations

import ast
import heapq
import importlib.util
import math
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import pytest

from sim.devices.presence_node import coolix_command
from sim.esphome_api import UNAVAILABLE

from veyviz_agent.agent import VeyvizAgent
from veyviz_agent.clock import IST
from veyviz_agent.climate import (
    AC_COMMAND_FAILED,
    AC_FEEDBACK_UNAVAILABLE,
    ACCommand,
    ACConfig,
    ClimateConfigurationError,
    ClimateModule,
    CoolixTransport,
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_VERIFY_DELAY_S,
    IRProtocol,
    LearnedTransport,
    MIN_FIT_SAMPLES,
    NativeTransport,
    ThermalSample,
    coolix_words,
    fit_thermal_model,
    heat_index_c,
    protocol_for_brand,
    transport_for,
)
from veyviz_agent.store import Store
from veyviz_agent.types import AlertTier, Confidence

#: Fixed epoch. A test that starts "now" behaves differently in June and
#: December, and this one is about a June afternoon in Kochi.
START = datetime(2025, 6, 1, 14, 0, 0, tzinfo=IST)

CLIMATE_PY = Path(__file__).resolve().parents[1] / "veyviz_agent" / "climate.py"
REPO_ROOT = Path(__file__).resolve().parents[2]

#: ``sim/world/houses/default.yaml``: ac_bed1 is rated 1150 W with 75 W standby,
#: and ``ac_ir_command_lost`` asserts over 1000 W while the compressor runs.
RUNNING_W = 1225.0
STANDBY_W = 75.0
OFF_W = 0.0


# --------------------------------------------------------------------- clocks


class _Timer:
    """A cancellable scheduled callback, the shape ``Clock`` hands back."""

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

    def __init__(self, start: datetime) -> None:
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
        heapq.heappush(
            self._heap, (self._now + timedelta(seconds=delay), self._next_seq(), timer)
        )
        return timer

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def advance(self, seconds: float) -> None:
        """Run virtual time forward, firing everything due in order."""
        target = self._now + timedelta(seconds=seconds)
        while self._heap and self._heap[0][0] <= target:
            when, _seq, timer = heapq.heappop(self._heap)
            self._now = when
            if timer.cancelled:
                continue
            timer.callback()
            if timer.period is not None and not timer.cancelled:
                heapq.heappush(
                    self._heap,
                    (when + timedelta(seconds=timer.period), self._next_seq(), timer),
                )
        self._now = target


# -------------------------------------------------------------------- devices


@dataclass(frozen=True)
class _Update:
    """The shape ``VeyvizAgent._on_state`` unpacks."""

    object_id: str
    state: Any


class FakeNode:
    """One device with the API client's surface and nothing else.

    Mirrors ``sim.esphome_api.APIClient`` where it matters: the state cache is
    written before listeners fire, :meth:`execute_service` records the call and
    returns nothing (an IR blast has no acknowledgement to give), and
    :meth:`drop` blanks every cached value without pushing anything.
    """

    def __init__(self, name: str, object_ids: Iterable[str]) -> None:
        self.name = name
        self.connected = True
        self.states: Dict[str, Any] = {oid: UNAVAILABLE for oid in object_ids}
        self.commands: List[Tuple[str, Dict[str, Any]]] = []
        self.services: List[Tuple[str, Dict[str, Any]]] = []
        self._listeners: List[Callable[[_Update], None]] = []

    def list_entities(self) -> List[Dict[str, Any]]:
        return [{"object_id": oid, "kind": "sensor"} for oid in self.states]

    def on_state(self, callback: Callable[[_Update], None]) -> None:
        self._listeners.append(callback)

    def state_of(self, object_id: str) -> Any:
        return self.states.get(object_id, UNAVAILABLE)

    def send_command(self, object_id: str, **command: Any) -> None:
        self.commands.append((object_id, dict(command)))

    def execute_service(self, name: str, **kwargs: Any) -> None:
        """Exactly as one-way as the real thing: it records and returns None."""
        self.services.append((name, dict(kwargs)))

    def publish(self, object_id: str, value: Any) -> None:
        self.states[object_id] = value
        for callback in list(self._listeners):
            callback(_Update(object_id, value))

    def set_quietly(self, object_id: str, value: Any) -> None:
        """Change the cached value without pushing -- what a poll would find."""
        self.states[object_id] = value

    def drop(self) -> None:
        self.connected = False
        for object_id in self.states:
            self.states[object_id] = UNAVAILABLE


# ------------------------------------------------------------------- fixtures


class Harness:
    """An agent with one AC: a bed1 presence node, a meter and the module."""

    def __init__(self, *, tick_s: float = 0.0, **unit: Any) -> None:
        self.clock = FakeClock(START)
        self.blaster = FakeNode(
            "presence_bed1", ("temperature", "humidity", "ir_last_received")
        )
        self.meter = FakeNode("sw_bed1", ("meter_power",))
        self.outdoor = FakeNode("presence_outdoor", ("temperature",))
        self.store = Store()
        self.agent = VeyvizAgent(site="test", clock=self.clock, store=self.store)

        settings: Dict[str, Any] = {
            "name": "ac_bed1",
            "room": "bed1",
            "power_entity": "sw_bed1.meter_power",
            "blaster_device": "presence_bed1",
            "indoor_temperature_entity": "presence_bed1.temperature",
            "indoor_humidity_entity": "presence_bed1.humidity",
            "remote_entity": "presence_bed1.ir_last_received",
        }
        settings.update(unit)
        self.config = ACConfig(**settings)
        self.climate = ClimateModule(
            [self.config],
            outdoor_temperature_entity="presence_outdoor.temperature",
            # Sampling is off by default: the closed-loop tests care about
            # fifteen-second windows and a minute tick firing inside them would
            # be noise. The thermal tests feed samples in directly.
            tick_s=tick_s,
        )
        self.agent.register("climate", self.climate)
        self.agent.attach(
            clients={
                "presence_bed1": self.blaster,
                "sw_bed1": self.meter,
                "presence_outdoor": self.outdoor,
            }
        )

    # -------------------------------------------------------------- stimulus

    def power(self, watts: float, *, push: bool = True) -> None:
        if push:
            self.meter.publish("meter_power", watts)
        else:
            self.meter.set_quietly("meter_power", watts)

    def room(self, temperature_c: float, humidity_pct: float = 60.0) -> None:
        self.blaster.set_quietly("temperature", temperature_c)
        self.blaster.set_quietly("humidity", humidity_pct)

    def outside(self, temperature_c: float) -> None:
        self.outdoor.set_quietly("temperature", temperature_c)

    # ---------------------------------------------------------------- reading

    @property
    def frames(self) -> List[Tuple[str, Dict[str, Any]]]:
        """Every IR frame the node was asked to transmit."""
        return self.blaster.services

    def alerts(self, alert_type: str) -> List[Dict[str, Any]]:
        return self.agent.alerts_of(alert_type)


@pytest.fixture()
def hub() -> Harness:
    return Harness()


# --------------------------------------------------------- synthetic physics
#
# A room obeying exactly the model climate.py claims to fit. The coefficients
# are the answer the regression has to find, and the same equation is what the
# pre-cool test uses to check the predicted start time was really early enough.

TRUE_K = 0.0060  # per minute, per degree of indoor/outdoor difference
TRUE_C = 0.1100  # degrees per compressor-minute
OUTDOOR_C = 31.0


def _step(indoor_c: float, duty: float, minutes: float, outdoor_c: float) -> float:
    """Exact solution of ``dT/dt = k(T_out - T) - c*duty`` over ``minutes``."""
    asymptote = outdoor_c - (TRUE_C * duty / TRUE_K)
    return asymptote + (indoor_c - asymptote) * math.exp(-TRUE_K * minutes)


def synthetic_samples(
    *,
    start: datetime = START,
    indoor_c: float = 30.0,
    outdoor_c: Optional[float] = OUTDOOR_C,
    minutes: int = 240,
    block: int = 20,
) -> List[ThermalSample]:
    """Four hours of one-minute samples with the compressor duty cycling.

    The duty has to alternate: with the compressor never off there is nothing to
    separate "this AC cools well" from "this room does not warm up", and the
    regression is right to refuse such data. ``block`` is how many minutes each
    run lasts.
    """
    samples: List[ThermalSample] = []
    temperature = indoor_c
    at = start
    for index in range(minutes):
        duty = 1.0 if (index // block) % 2 == 0 else 0.0
        samples.append(
            ThermalSample(
                at=at,
                indoor_c=temperature,
                outdoor_c=outdoor_c,
                compressor=duty,
            )
        )
        temperature = _step(temperature, duty, 1.0, outdoor_c or OUTDOOR_C)
        at = at + timedelta(minutes=1)
    return samples


# =========================================================== the closed loop


def test_ir_retries_when_power_does_not_change(hub: Harness) -> None:
    """``ac_ir_command_lost``, from the hub's side of the wire.

    A wardrobe door is in front of the blaster. The frame is transmitted and the
    node reports success, because transmitting is all it can know about. The AC
    was never addressed, its state is bit-for-bit unchanged, and the circuit
    keeps drawing 1225 W. Nothing anywhere raises, returns False, or publishes a
    diagnostic -- so the only thing that can notice is the meter.
    """
    hub.power(RUNNING_W)
    pending = hub.climate.command("ac_bed1", ACCommand(power=False, setpoint_c=24.0))

    assert len(hub.frames) == 1, "the frame goes out immediately"
    assert hub.frames[0][0] == "send_ir_coolix"
    assert pending.attempts == 1
    assert not pending.resolved

    # Before the window closes the hub has learned nothing and must not act.
    hub.clock.advance(DEFAULT_VERIFY_DELAY_S - 1.0)
    assert len(hub.frames) == 1

    # Fifteen seconds: still 1225 W, so the frame was lost. Send it again.
    hub.clock.advance(1.0)
    assert len(hub.frames) == 2
    assert pending.attempts == 2
    assert not pending.resolved

    hub.clock.advance(DEFAULT_VERIFY_DELAY_S)
    assert len(hub.frames) == 3
    assert pending.attempts == 3

    # The retries are the identical frame, not an escalating guess.
    assert hub.frames[0][1] == hub.frames[1][1] == hub.frames[2][1]
    assert hub.alerts(AC_COMMAND_FAILED) == [], "three sends, no verdict yet"


def test_notifies_after_three_failures(hub: Harness) -> None:
    """The budget is three. After that the hub stops and tells somebody.

    An obstruction that survived three frames forty-five seconds apart is not
    going to yield to a fourth, and a retry loop with no exit condition is how a
    node ends up blasting IR at a wardrobe until the battery dies.
    """
    hub.power(RUNNING_W)
    pending = hub.climate.command("ac_bed1", ACCommand(power=False))

    hub.clock.advance(DEFAULT_VERIFY_DELAY_S * DEFAULT_MAX_ATTEMPTS)

    assert len(hub.frames) == DEFAULT_MAX_ATTEMPTS
    assert pending.resolved and not pending.verified

    raised = hub.alerts(AC_COMMAND_FAILED)
    assert len(raised) == 1
    alert = raised[0]
    assert alert["room"] == "bed1"
    assert alert["attempts"] == DEFAULT_MAX_ATTEMPTS
    assert alert["power_w"] == pytest.approx(RUNNING_W)
    # A unit that will not switch off burns a kilowatt with no upper bound, so
    # it is money -- and it is not worth waking anybody at 3am, so it is not
    # SAFETY. Both halves of that judgement are asserted.
    assert alert["tier"] == AlertTier.FINANCIAL.value

    # And it stops. A fourth frame after the alert would make the alert a lie.
    hub.clock.advance(DEFAULT_VERIFY_DELAY_S * 4)
    assert len(hub.frames) == DEFAULT_MAX_ATTEMPTS
    assert len(hub.alerts(AC_COMMAND_FAILED)) == 1


def test_failed_turn_on_is_only_informational(hub: Harness) -> None:
    """A unit that will not start costs nothing and is visibly not working.

    The person who asked for it is standing in the room. Spending one of the
    two monthly pushes on telling them what they can already see is how an
    alerting system becomes one nobody reads.
    """
    hub.power(OFF_W)
    hub.climate.command("ac_bed1", ACCommand(power=True, setpoint_c=24.0))
    hub.clock.advance(DEFAULT_VERIFY_DELAY_S * DEFAULT_MAX_ATTEMPTS)

    raised = hub.alerts(AC_COMMAND_FAILED)
    assert len(raised) == 1
    assert raised[0]["tier"] == AlertTier.INFORMATIONAL.value


def test_no_retry_when_the_circuit_agrees(hub: Harness) -> None:
    """The obstruction is cleared: the draw goes away and the loop closes."""
    hub.power(RUNNING_W)
    pending = hub.climate.command("ac_bed1", ACCommand(power=False))
    assert len(hub.frames) == 1

    # The frame landed. The compressor stops and the circuit falls to zero --
    # which is the evidence of success, from the same sensor that would have
    # been the evidence of failure.
    hub.power(OFF_W, push=False)
    hub.clock.advance(DEFAULT_VERIFY_DELAY_S)

    assert len(hub.frames) == 1
    assert pending.resolved and pending.verified
    assert hub.alerts(AC_COMMAND_FAILED) == []


def test_a_pushed_reading_can_close_the_loop_early(hub: Harness) -> None:
    """Success detected sooner is still success, so stop waiting.

    The fifteen seconds exist to give a compressor time to answer, not to make
    the hub sit on an answer it already has. Only ever shortens the window.
    """
    hub.power(RUNNING_W)
    pending = hub.climate.command("ac_bed1", ACCommand(power=False))

    hub.clock.advance(4.0)
    hub.power(OFF_W)  # pushed, not polled

    assert pending.resolved and pending.verified
    hub.clock.advance(DEFAULT_VERIFY_DELAY_S * 3)
    assert len(hub.frames) == 1, "the scheduled check must have been cancelled"


def test_commanding_off_a_unit_already_off_succeeds_immediately(hub: Harness) -> None:
    """Verification is absolute, not a delta from the reading at send time.

    A unit that is already off has nothing to change. Asking "did the power
    change?" would retry three times and then alert about a command that was
    obeyed before it was sent.
    """
    hub.power(OFF_W)
    pending = hub.climate.command("ac_bed1", ACCommand(power=False))
    hub.clock.advance(DEFAULT_VERIFY_DELAY_S)

    assert len(hub.frames) == 1
    assert pending.verified
    assert hub.alerts(AC_COMMAND_FAILED) == []


def test_standby_draw_counts_as_on(hub: Harness) -> None:
    """An AC at its setpoint idles at standby; that is still "on".

    The unit's compressor is off because the room is cold enough, not because
    the unit is. Requiring running power would make every successful turn-on in
    an already-cool room look like a lost frame.
    """
    hub.power(OFF_W)
    pending = hub.climate.command("ac_bed1", ACCommand(power=True))
    hub.power(STANDBY_W, push=False)
    hub.clock.advance(DEFAULT_VERIFY_DELAY_S)

    assert pending.verified
    assert len(hub.frames) == 1


def test_unreadable_meter_is_neither_success_nor_failure(hub: Harness) -> None:
    """Silence beats a wrong number, on this side of the wire too.

    A meter that is not reporting is not evidence that the command failed, and
    resending against it forever would be a loop with no exit. The hub looks
    again a bounded number of times, then says plainly that it cannot know.
    """
    hub.power(RUNNING_W)
    pending = hub.climate.command("ac_bed1", ACCommand(power=False))
    hub.meter.drop()

    hub.clock.advance(DEFAULT_VERIFY_DELAY_S * 8)

    assert len(hub.frames) == 1, "an unknown reading must not consume a retry"
    assert pending.resolved and not pending.verified
    assert hub.alerts(AC_COMMAND_FAILED) == []

    unverifiable = hub.alerts(AC_FEEDBACK_UNAVAILABLE)
    assert len(unverifiable) == 1
    assert unverifiable[0]["tier"] == AlertTier.INFORMATIONAL.value
    assert unverifiable[0]["power_entity"] == "sw_bed1.meter_power"


def test_a_new_command_supersedes_the_one_in_flight(hub: Harness) -> None:
    """Two retry loops arguing about one compressor is how a unit cycles."""
    hub.power(RUNNING_W)
    first = hub.climate.command("ac_bed1", ACCommand(power=False))
    hub.clock.advance(5.0)
    second = hub.climate.command("ac_bed1", ACCommand(power=True, setpoint_c=23.0))

    assert first.resolved and not first.verified
    assert hub.climate.pending("ac_bed1") is second

    # The abandoned loop's timer would have fallen due here and resent the
    # "off" frame. Two frames total is the proof that it did not: the "off",
    # then the "on" that replaced it and which the still-running circuit
    # immediately confirms.
    hub.clock.advance(DEFAULT_VERIFY_DELAY_S)
    assert len(hub.frames) == 2
    assert coolix_command(*_words(hub.frames[-1])).get("power") is True
    assert second.verified and second.attempts == 1


def test_an_unreachable_node_does_not_burn_retries(hub: Harness) -> None:
    """A link the hub can see is down is not the failure retries are for.

    Retries exist for frames that were genuinely transmitted and genuinely
    ignored -- an unobservable event. A disconnected node is observable, so it
    is reported straight away rather than three times slowly.
    """
    hub.power(RUNNING_W)
    hub.blaster.drop()
    pending = hub.climate.command("ac_bed1", ACCommand(power=False))

    assert hub.frames == []
    assert pending.attempts == 0
    assert pending.resolved and not pending.verified
    assert len(hub.alerts(AC_COMMAND_FAILED)) == 1


def test_stop_does_not_switch_the_air_conditioner(hub: Harness) -> None:
    """A hub shutting down must leave the house exactly as it found it."""
    hub.power(RUNNING_W)
    hub.climate.command("ac_bed1", ACCommand(power=False))
    sent = len(hub.frames)

    hub.agent.detach()
    hub.clock.advance(DEFAULT_VERIFY_DELAY_S * 10)

    assert len(hub.frames) == sent
    assert hub.meter.commands == []
    assert hub.blaster.commands == []


def test_the_loop_is_recorded_in_the_store(hub: Harness) -> None:
    """A customer asking "why is the AC on" gets a timeline, not a shrug."""
    hub.power(RUNNING_W)
    hub.climate.command("ac_bed1", ACCommand(power=False), reason="manual")
    hub.clock.advance(DEFAULT_VERIFY_DELAY_S * DEFAULT_MAX_ATTEMPTS)

    sends = hub.store.events("climate.ir_sent")
    lost = hub.store.events("climate.ir_lost")
    resolved = hub.store.events("climate.command_resolved")
    assert len(sends) == DEFAULT_MAX_ATTEMPTS
    assert len(lost) == DEFAULT_MAX_ATTEMPTS - 1
    assert [event["outcome"] for event in resolved] == ["failed"]
    assert lost[0]["power_w"] == pytest.approx(RUNNING_W)


# ================================================================ transports


def _words(frame: Tuple[str, Dict[str, Any]]) -> Tuple[int, int]:
    return frame[1]["code_first"], frame[1]["code_second"]


def test_coolix_words_round_trip_through_the_device_decoder() -> None:
    """The hub's encoder and the node's decoder must still agree.

    ``hub/`` may not import ``sim``, so the Coolix packing is transcribed rather
    than shared. This test is allowed to import the simulator and does, because
    a transcription nothing checks is a transcription that rots -- and it would
    rot into an AC that ignores the hub, which is indistinguishable from a
    blocked line of sight and would send everyone hunting the wrong fault.
    """
    for command in (
        ACCommand(power=True, mode="cool", setpoint_c=24.0, fan="auto"),
        ACCommand(power=True, mode="dry", setpoint_c=18.0, fan="low"),
        ACCommand(power=True, mode="fan", setpoint_c=30.0, fan="high"),
        ACCommand(power=False, mode="cool", setpoint_c=25.0, fan="medium"),
    ):
        decoded = coolix_command(*coolix_words(command))
        assert decoded["power"] is command.power
        assert decoded["mode"] == command.mode
        assert decoded["setpoint"] == pytest.approx(command.setpoint_c)
        assert decoded["fan"] == command.fan


def test_brand_map_covers_the_coolix_market() -> None:
    """The survey records a brand; the hub turns that into a protocol."""
    for brand in ("Voltas", "blue star", "Carrier", "LLOYD", "midea"):
        assert protocol_for_brand(brand) is IRProtocol.COOLIX
    assert protocol_for_brand("Daikin") is IRProtocol.DAIKIN
    assert protocol_for_brand("O General") is IRProtocol.O_GENERAL
    # An unknown brand is not an error: it means learning the remote.
    assert protocol_for_brand("some local assembler") is None
    assert protocol_for_brand(None) is None


def test_transport_tiers_are_chosen_in_order() -> None:
    """Native beats learned beats decoded, and each for a stated reason."""
    common = {"room": "bed1", "power_entity": "sw_bed1.meter_power"}

    coolix = transport_for(
        ACConfig(name="a", blaster_device="presence_bed1", brand="voltas", **common)
    )
    assert isinstance(coolix, CoolixTransport)

    learned = transport_for(
        ACConfig(
            name="b",
            blaster_device="presence_bed1",
            protocol=IRProtocol.LEARNED,
            learned_codes={"off": (9000, 4500, 560)},
            **common,
        )
    )
    assert isinstance(learned, LearnedTransport)

    native = transport_for(
        ACConfig(name="c", native_entity="ac_bed1.climate", **common)
    )
    assert isinstance(native, NativeTransport)
    assert native.one_way is False


def test_a_protocol_with_no_encoder_is_refused_at_load_time() -> None:
    """On the installer's laptop, not on the first hot night.

    The message has to name the fix -- learn the customer's own remote -- or the
    refusal is just an obstacle.
    """
    with pytest.raises(ClimateConfigurationError) as caught:
        transport_for(
            ACConfig(
                name="ac_bed1",
                room="bed1",
                power_entity="sw_bed1.meter_power",
                blaster_device="presence_bed1",
                protocol=IRProtocol.DAIKIN,
            )
        )
    assert "learned_codes" in str(caught.value)


def test_a_learned_command_that_was_never_taught_is_refused() -> None:
    """Replaying the nearest frame would set a temperature nobody asked for."""
    harness = Harness(
        protocol=IRProtocol.LEARNED, learned_codes={"off": (9000, 4500, 560)}
    )
    harness.power(RUNNING_W)
    pending = harness.climate.command("ac_bed1", ACCommand(power=True, setpoint_c=19.0))
    assert pending.attempts == 0
    assert harness.frames == []

    harness.climate.command("ac_bed1", ACCommand(power=False))
    assert harness.frames[-1][0] == "send_ir_raw"
    assert harness.frames[-1][1]["timings"] == [9000, 4500, 560]


def test_a_native_unit_is_still_verified_against_the_circuit() -> None:
    """A WiFi AC reports what it believes, which is not evidence of a compressor.

    The native tier goes through ``agent.command`` because here there really is
    an entity -- but the closed loop runs unchanged. A unit that says "cooling"
    while its circuit draws nothing is telling the truth about its intention and
    nothing about the room.
    """
    clock = FakeClock(START)
    unit = FakeNode("ac_bed1", ("climate",))
    meter = FakeNode("sw_bed1", ("meter_power",))
    agent = VeyvizAgent(site="test", clock=clock, store=Store())
    module = ClimateModule(
        [
            ACConfig(
                name="ac_bed1",
                room="bed1",
                power_entity="sw_bed1.meter_power",
                native_entity="ac_bed1.climate",
            )
        ]
    )
    agent.register("climate", module)
    agent.attach(clients={"ac_bed1": unit, "sw_bed1": meter})

    meter.publish("meter_power", RUNNING_W)
    module.command("ac_bed1", ACCommand(power=False, setpoint_c=24.0))
    assert unit.commands == [
        ("climate", {"mode": "off", "target_temperature": 24.0, "fan_mode": "auto"})
    ]

    clock.advance(DEFAULT_VERIFY_DELAY_S)
    assert len(unit.commands) == 2, "the circuit disagreed, so it was told again"


def test_snapshot_is_what_the_app_renders(hub: Harness) -> None:
    hub.room(29.0, humidity_pct=70.0)
    hub.power(RUNNING_W, push=False)
    for sample in synthetic_samples():
        hub.climate.observe("bed1", sample)
    hub.climate.refit("bed1", now=START + timedelta(hours=5))

    view = hub.climate.snapshot()["ac_bed1"]
    assert view["room"] == "bed1"
    assert view["transport"] == "coolix IR via presence_bed1"
    assert view["power_w"] == pytest.approx(RUNNING_W)
    assert view["heat_index"] is not None
    assert view["preferred_setpoint_c"] is None, "nothing learned yet"
    assert "compressor-minute" in view["model"]
    assert view["pending"] is None

    hub.climate.command("ac_bed1", ACCommand(power=False))
    assert hub.climate.snapshot()["ac_bed1"]["pending"]["attempts"] == 1


def test_an_unreadable_stored_model_is_discarded_not_trusted(hub: Harness) -> None:
    """A corrupt baseline must not become a confident pre-cool time."""
    hub.store.put_baseline("thermal.bed1", {"room": "bed1", "cool_rate": "wet"})
    reborn = ClimateModule([hub.config])
    hub.agent.register("climate2", reborn)
    reborn.start()
    assert reborn.model("bed1") is None


def test_a_duplicate_unit_is_refused() -> None:
    config = ACConfig(name="ac_bed1", room="bed1", power_entity="sw_bed1.meter_power",
                      blaster_device="presence_bed1")
    with pytest.raises(ClimateConfigurationError):
        ClimateModule([config, config])
    with pytest.raises(ClimateConfigurationError):
        ACConfig(
            name="ac_bed1",
            room="bed1",
            power_entity="sw_bed1.meter_power",
            off_max_w=900.0,
            running_w=400.0,
        )
    with pytest.raises(ClimateConfigurationError):
        ACCommand(power=True, mode="turbo")


def test_commanding_an_unconfigured_unit_names_the_ones_that_exist(
    hub: Harness,
) -> None:
    with pytest.raises(ClimateConfigurationError) as caught:
        hub.climate.set_power("ac_bed2", True)
    assert "ac_bed1" in str(caught.value)


def test_power_entity_is_required() -> None:
    """Without a meter the hub is not controlling an AC, it is shouting at one."""
    with pytest.raises(ClimateConfigurationError) as caught:
        ACConfig(name="ac_bed1", room="bed1", power_entity="")
    assert "one-way" in str(caught.value)


def test_from_config_builds_the_reference_house() -> None:
    module = ClimateModule.from_config(
        {
            "climate": {
                "outdoor_temperature_entity": "presence_outdoor.temperature",
                "tick_s": 30,
                "units": {
                    "ac_bed1": {
                        "room": "bed1",
                        "power_entity": "sw_bed1.meter_power",
                        "blaster_device": "presence_bed1",
                        "brand": "Voltas",
                        "indoor_temperature_entity": "presence_bed1.temperature",
                    }
                },
            }
        }
    )
    unit = module.units["ac_bed1"]
    assert unit.protocol is IRProtocol.COOLIX
    assert module.tick_s == 30.0
    assert isinstance(module.transports["ac_bed1"], CoolixTransport)

    with pytest.raises(ClimateConfigurationError):
        ClimateModule.from_config(
            {"climate": {"units": {"ac_bed1": {"room": "bed1", "wattage": 1150}}}}
        )


# ============================================================ thermal model


def test_thermal_fit_recovers_the_generating_coefficients() -> None:
    """Regression on observed data, checked against the data's own physics.

    The synthetic room really does obey ``dT/dt = k(T_out - T) - c*duty``, so a
    fit that is doing arithmetic rather than modelling would miss the numbers.
    """
    model = fit_thermal_model("bed1", synthetic_samples(), fitted_at=START)
    assert model is not None
    assert model.cool_rate == pytest.approx(TRUE_C, rel=0.05)
    assert model.k_gain is not None
    assert model.k_gain == pytest.approx(TRUE_K, rel=0.05)
    assert model.r_squared > 0.9
    assert model.confidence is Confidence.ESTIMATED
    assert "compressor-minute" in model.describe()


def _to_the_minute(at: datetime) -> datetime:
    """Round to the nearest minute -- what the app would render."""
    return (at + timedelta(seconds=30)).replace(second=0, microsecond=0)


def test_precool_start_time_from_model() -> None:
    """*To reach 25 C by 22:00, start at 21:34.*

    The whole point of fitting the room. Two independent checks: the hub's
    answer is the wall-clock time in the contract, and running the *generating*
    equation forward from that time really does land the room on 25 C at 22:00 --
    so the model can only pass by being right about the physics.
    """
    harness = Harness()
    harness.climate._models["bed1"] = fit_thermal_model(  # fitted, not injected
        "bed1", synthetic_samples(), fitted_at=START
    )
    harness.room(27.1, humidity_pct=62.0)
    harness.outside(OUTDOOR_C)

    deadline = START.replace(hour=22, minute=0, second=0)
    start = harness.climate.precool_start("ac_bed1", 25.0, deadline)

    assert start is not None
    # The sentence in the contract, to the minute a customer would be shown.
    assert _to_the_minute(start).strftime("%H:%M") == "21:34"

    minutes = (deadline - start).total_seconds() / 60.0
    temperature = 27.1
    for _ in range(int(minutes * 60)):
        temperature = _step(temperature, 1.0, 1.0 / 60.0, OUTDOOR_C)
    assert temperature == pytest.approx(25.0, abs=0.1)


def test_precool_plan_labels_its_estimate() -> None:
    """Rule 5: an estimated figure is labelled everywhere it is displayed."""
    harness = Harness()
    harness.climate._models["bed1"] = fit_thermal_model(
        "bed1", synthetic_samples(), fitted_at=START
    )
    harness.room(28.5)
    harness.outside(OUTDOOR_C)

    plan = harness.climate.precool_plan(
        "ac_bed1", 25.0, START.replace(hour=22, minute=0)
    )
    assert plan["minutes"].confidence is Confidence.ESTIMATED
    assert plan["minutes"].value == pytest.approx(41.6, abs=1.0)

    # No model for a room the hub has never fitted: unknown, not a guess.
    harness.climate._models.pop("bed1")
    unfitted = harness.climate.precool_plan(
        "ac_bed1", 25.0, START.replace(hour=22, minute=0)
    )
    assert unfitted["start_at"] is None
    assert unfitted["minutes"].confidence is Confidence.UNKNOWN
    assert unfitted["minutes"].value is None


def test_precool_that_is_already_late_starts_now() -> None:
    """Start immediately and get as close as possible -- what a person would do."""
    harness = Harness()
    harness.climate._models["bed1"] = fit_thermal_model(
        "bed1", synthetic_samples(), fitted_at=START
    )
    harness.room(30.0)
    harness.outside(OUTDOOR_C)

    deadline = START + timedelta(minutes=3)
    assert harness.climate.precool_start("ac_bed1", 25.0, deadline) == harness.clock.now


def test_schedule_precool_fires_the_command_at_the_computed_time() -> None:
    """The plan is not advice: the module holds the timer and sends the frame."""
    harness = Harness()
    harness.climate._models["bed1"] = fit_thermal_model(
        "bed1", synthetic_samples(), fitted_at=START
    )
    harness.room(27.1)
    harness.outside(OUTDOOR_C)
    harness.power(OFF_W)

    deadline = START + timedelta(minutes=60)
    start = harness.climate.schedule_precool("ac_bed1", 25.0, deadline)
    assert start is not None
    wait = (start - START).total_seconds()

    harness.clock.advance(wait - 1.0)
    assert harness.frames == []

    harness.clock.advance(1.0)
    assert len(harness.frames) == 1
    command = coolix_command(*_words(harness.frames[0]))
    assert command["power"] is True
    assert command["setpoint"] == pytest.approx(25.0)


def test_rescheduling_a_precool_moves_it_rather_than_adding_one() -> None:
    harness = Harness()
    harness.climate._models["bed1"] = fit_thermal_model(
        "bed1", synthetic_samples(), fitted_at=START
    )
    harness.room(27.1)
    harness.outside(OUTDOOR_C)
    harness.power(OFF_W)

    harness.climate.schedule_precool("ac_bed1", 25.0, START + timedelta(minutes=60))
    harness.climate.schedule_precool("ac_bed1", 25.0, START + timedelta(minutes=90))
    harness.clock.advance(3600.0 * 2)

    # One command was issued, not two. (It is then retried, because nothing in
    # this test ever lets the circuit come alive -- that is the closed loop
    # doing its job, and it is one command's worth of frames.)
    assert len(harness.climate.history) == 1, "the first timer must have been cancelled"
    assert len(harness.frames) == DEFAULT_MAX_ATTEMPTS


def test_fit_refuses_data_with_no_compressor_contrast() -> None:
    """Every sample with the compressor running makes the system singular.

    Cooling and the room's own thermal gain become inseparable, and an inverted
    near-singular matrix returns huge coefficients that fit the noise exactly.
    Refusing is the honest answer.
    """
    always_on = [
        ThermalSample(
            at=START + timedelta(minutes=i), indoor_c=29.0 - 0.1 * i,
            outdoor_c=OUTDOOR_C, compressor=1.0,
        )
        for i in range(60)
    ]
    assert fit_thermal_model("bed1", always_on) is None

    always_off = [
        ThermalSample(
            at=START + timedelta(minutes=i), indoor_c=27.0 + 0.01 * i,
            outdoor_c=OUTDOOR_C, compressor=0.0,
        )
        for i in range(60)
    ]
    assert fit_thermal_model("bed1", always_off) is None


def test_fit_refuses_too_few_intervals() -> None:
    """Below the floor the coefficients are noise wearing a model's clothes."""
    assert fit_thermal_model("bed1", synthetic_samples(minutes=6, block=2)) is None
    plenty = fit_thermal_model("bed1", synthetic_samples(minutes=60, block=10))
    assert plenty is not None and plenty.samples >= MIN_FIT_SAMPLES


def test_fit_ignores_intervals_across_a_gap() -> None:
    """A two-hour hole is a hub that was rebooting, not an observation.

    Differencing across it would report the whole afternoon's drift as one
    minute of change and pull the coefficients somewhere fictional.
    """
    samples = synthetic_samples(minutes=60, block=10)
    later = [
        ThermalSample(
            at=s.at + timedelta(hours=3),
            indoor_c=s.indoor_c,
            outdoor_c=s.outdoor_c,
            compressor=s.compressor,
        )
        for s in synthetic_samples(minutes=60, block=10)
    ]
    model = fit_thermal_model("bed1", samples + later)
    assert model is not None
    # 59 + 59 usable intervals; the three-hour jump between the halves is not one.
    assert model.samples == 118
    assert model.cool_rate == pytest.approx(TRUE_C, rel=0.05)


def test_a_site_with_no_outdoor_sensor_gets_the_weaker_model_and_says_so() -> None:
    """No assumed ambient. The model reports what it does not have.

    Regressing against a guessed outdoor temperature would produce a warm-up
    coefficient fitted to a constant, which is worse than not having one --
    it looks like knowledge.
    """
    model = fit_thermal_model("bed1", synthetic_samples(outdoor_c=None))
    assert model is not None
    assert model.k_gain is None
    assert model.floor_c(31.0) is None
    assert "no outdoor sensor" in model.describe()

    # The linear fallback: still useful, and understates the time on a hot day.
    linear = model.cool_minutes(28.0, 25.0)
    assert linear == pytest.approx(3.0 / model.cool_rate, rel=1e-6)
    assert model.warm_minutes(25.0, 28.0, 31.0) is None


def test_cool_minutes_refuses_a_target_the_unit_cannot_reach() -> None:
    """An unreachable target is not a very long wait, it is a "no".

    ``T_out - c/k`` is where the room settles with the compressor running flat
    out. Below it the exponential never arrives, and a number like "1400
    minutes" would be presented to a customer as a plan.
    """
    model = fit_thermal_model("bed1", synthetic_samples(), fitted_at=START)
    assert model is not None
    floor = model.floor_c(OUTDOOR_C)
    assert floor is not None and floor < 20.0

    assert model.cool_minutes(29.0, floor - 1.0, OUTDOOR_C) is None
    assert model.cool_minutes(25.0, 26.0, OUTDOOR_C) == 0.0  # already colder
    assert model.cool_minutes(29.0, 25.0, OUTDOOR_C) is not None


def test_warm_minutes_answers_how_early_is_too_early() -> None:
    """A room pre-cooled ninety minutes ahead has warmed up by the arrival."""
    model = fit_thermal_model("bed1", synthetic_samples(), fitted_at=START)
    assert model is not None

    minutes = model.warm_minutes(24.0, 26.0, OUTDOOR_C)
    assert minutes is not None
    drift = model.temperature_after(minutes, 24.0, OUTDOOR_C, cooling=False)
    assert drift == pytest.approx(26.0, abs=0.05)

    # It never warms past outdoors on its own, and says so rather than
    # returning an enormous number.
    assert model.warm_minutes(24.0, OUTDOOR_C + 1.0, OUTDOOR_C) is None


def test_sampling_reads_the_meter_not_the_commanded_state() -> None:
    """Duty comes from the circuit, because the commanded state may be fiction.

    That is the entire premise of the module: the hub can be told an AC is off
    and be wrong. Feeding a commanded state into the regression would fit the
    hub's beliefs rather than the room.
    """
    harness = Harness(tick_s=60.0)
    harness.room(29.0)
    harness.outside(OUTDOOR_C)
    harness.power(RUNNING_W, push=False)
    harness.clock.advance(60.0)

    harness.climate.command("ac_bed1", ACCommand(power=False))  # a frame that is lost
    harness.clock.advance(60.0)

    samples = harness.climate.samples("bed1")
    assert samples, "the tick must have sampled"
    assert all(sample.compressor == 1.0 for sample in samples)


def test_sampling_records_nothing_when_it_cannot_read_the_room() -> None:
    """A hole is not a sample. An unavailable sensor writes no row at all."""
    harness = Harness(tick_s=60.0)
    harness.outside(OUTDOOR_C)
    harness.power(RUNNING_W, push=False)
    harness.clock.advance(300.0)
    assert harness.climate.samples("bed1") == ()

    harness.room(29.0)
    harness.meter.drop()
    harness.clock.advance(300.0)
    assert harness.climate.samples("bed1") == ()


def test_a_fitted_model_survives_a_restart(hub: Harness) -> None:
    """Learned knowledge lives in the Store, not in a process's memory.

    A hub that forgot the room every time it rebooted would spend its life
    a fortnight away from being useful.
    """
    for sample in synthetic_samples():
        hub.climate.observe("bed1", sample)
    fitted = hub.climate.refit("bed1", now=START + timedelta(hours=5))
    assert fitted is not None

    stored = hub.store.get_baseline("thermal.bed1")
    assert stored is not None and stored["cool_rate"] == pytest.approx(fitted.cool_rate)

    reborn = ClimateModule([hub.config])
    hub.agent.register("climate2", reborn)
    reborn.start()
    restored = reborn.model("bed1")
    assert restored is not None
    assert restored.cool_rate == pytest.approx(fitted.cool_rate)
    assert restored.k_gain == pytest.approx(fitted.k_gain)


def test_a_failed_refit_keeps_the_previous_model(hub: Harness) -> None:
    """A heatwave is not a reason to forget everything the hub learned."""
    for sample in synthetic_samples():
        hub.climate.observe("bed1", sample)
    good = hub.climate.refit("bed1", now=START + timedelta(hours=5))
    assert good is not None

    later = START + timedelta(days=1)
    for index in range(120):
        hub.climate.observe(
            "bed1",
            ThermalSample(
                at=later + timedelta(minutes=index),
                indoor_c=26.0,
                outdoor_c=OUTDOOR_C,
                compressor=1.0,  # never off: singular
            ),
        )
    hub.climate.fit_window_s = 7200.0
    assert hub.climate.refit("bed1", now=later + timedelta(hours=2)) is good


# ==================================================================== comfort


def test_heat_index_matches_the_nws_table() -> None:
    """Published reference points, in Celsius.

    The NWS table gives 32.2 C (90 F) at 70% RH as 41.1 C (106 F). Kerala runs
    60-92% RH, so the difference between dry-bulb and apparent temperature is
    most of the year rather than an edge case.
    """
    assert heat_index_c(32.2, 70.0) == pytest.approx(41.1, abs=0.8)
    assert heat_index_c(26.7, 50.0) == pytest.approx(26.7, abs=0.8)
    # More humid is never more comfortable.
    assert heat_index_c(31.0, 90.0) > heat_index_c(31.0, 60.0)


def test_heat_index_is_unknown_without_humidity(hub: Harness) -> None:
    """A heat index from an assumed humidity is a made-up number with a name."""
    hub.blaster.set_quietly("temperature", 31.0)
    assert hub.climate.heat_index("bed1").confidence is Confidence.UNKNOWN

    hub.blaster.set_quietly("humidity", 85.0)
    reading = hub.climate.heat_index("bed1")
    assert reading.confidence is Confidence.MEASURED
    assert reading.value is not None and reading.value > 31.0
    assert reading.unit == "C"


def test_preference_is_learned_from_the_customers_own_remote(hub: Harness) -> None:
    """The receiver hears handsets, never the node's own blaster.

    ``ac_ir_command_lost`` asserts ``ir_last_received`` stays UNAVAILABLE while
    the hub transmits, precisely so a node cannot quote its own transmission
    back as an acknowledgement. That makes this channel unambiguous: anything
    arriving on it is a person reaching for the remote.
    """
    hub.room(31.0, humidity_pct=80.0)
    assert hub.climate.preferred_setpoint("bed1").confidence is Confidence.UNKNOWN

    hub.blaster.publish("ir_last_received", _coolix_text(23.0))
    learned = hub.climate.preferred_setpoint("bed1")
    assert learned.value == pytest.approx(23.0)
    assert learned.confidence is Confidence.ESTIMATED, "learned, never measured"

    # A republished identical frame is not a second press.
    hub.blaster.publish("ir_last_received", _coolix_text(23.0))
    assert hub.store.events("climate.manual_override").__len__() == 1

    # A further press moves the preference towards it without leaping to it.
    hub.blaster.publish("ir_last_received", _coolix_text(21.0))
    moved = hub.climate.preferred_setpoint("bed1").value
    assert moved is not None and 21.0 < moved < 23.0


def test_comfort_setpoint_leans_on_the_heat_index_by_at_most_a_degree(
    hub: Harness,
) -> None:
    """The customer has a remote. This has one degree of authority, not three."""
    hub.room(29.0, humidity_pct=60.0)
    hub.blaster.publish("ir_last_received", _coolix_text(24.0))
    assert hub.climate.comfort_setpoint("ac_bed1") == pytest.approx(24.0, abs=0.01)

    # A much heavier evening: cooler, but never by more than a degree.
    hub.room(34.0, humidity_pct=92.0)
    leaned = hub.climate.comfort_setpoint("ac_bed1")
    assert 23.0 <= leaned < 24.0

    # And a cool dry evening does not push it up beyond a degree either.
    hub.room(24.0, humidity_pct=45.0)
    assert hub.climate.comfort_setpoint("ac_bed1") <= 25.0


def test_comfort_setpoint_is_clamped_to_what_the_unit_may_be_asked_for(
    hub: Harness,
) -> None:
    hub.room(40.0, humidity_pct=95.0)
    for setpoint in (18.0, 30.0):
        hub.blaster.publish("ir_last_received", _coolix_text(setpoint))
    value = hub.climate.comfort_setpoint("ac_bed1")
    assert hub.config.min_setpoint_c <= value <= hub.config.max_setpoint_c


def test_set_power_uses_the_learned_setpoint(hub: Harness) -> None:
    """An AC frame carries every field, so even "on" states a temperature."""
    hub.room(29.0, humidity_pct=60.0)
    hub.blaster.publish("ir_last_received", _coolix_text(22.0))
    hub.power(OFF_W)

    hub.climate.set_power("ac_bed1", True)
    command = coolix_command(*_words(hub.frames[-1]))
    assert command["power"] is True
    assert command["setpoint"] == pytest.approx(22.0)


def _coolix_text(setpoint_c: float) -> str:
    """An ``ir_last_received`` value in the firmware's exact published format."""
    word = coolix_words(ACCommand(power=True, mode="cool", setpoint_c=setpoint_c))[0]
    return f"coolix:0x{word:06X},0x{word:06X}"


def test_switching_off_at_the_remote_teaches_nothing(hub: Harness) -> None:
    """"I am going out" says nothing about what temperature somebody likes."""
    hub.room(30.0, humidity_pct=70.0)
    word = coolix_words(ACCommand(power=False, mode="cool", setpoint_c=19.0))[0]
    hub.blaster.publish("ir_last_received", f"coolix:0x{word:06X},0x{word:06X}")
    assert hub.climate.preferred_setpoint("bed1").confidence is Confidence.UNKNOWN


def test_a_frame_from_another_protocol_is_ignored_not_guessed_at(hub: Harness) -> None:
    """``dump: all`` puts other protocols in the log; only Coolix is published."""
    hub.room(30.0, humidity_pct=70.0)
    hub.blaster.publish("ir_last_received", "nec:0x20DF10EF")
    hub.blaster.publish("ir_last_received", "coolix:notahexnumber,0x0")
    assert hub.climate.preferred_setpoint("bed1").confidence is Confidence.UNKNOWN


# ============================================================== architecture


def test_climate_never_imports_the_simulator() -> None:
    """The hub ships to real hardware; the simulator does not ship at all."""
    tree = ast.parse(CLIMATE_PY.read_text())
    imported: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    assert not [name for name in imported if name.split(".")[0] == "sim"]


def test_climate_reads_no_wall_clock() -> None:
    """Enforced with the repo's own AST checker rather than a fresh opinion."""
    spec = importlib.util.spec_from_file_location(
        "veyviz_wallclock_check_climate",
        REPO_ROOT / "tools" / "check_no_wallclock.py",
    )
    assert spec is not None and spec.loader is not None
    checker = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = checker
    spec.loader.exec_module(checker)

    for target in ("hub/veyviz_agent/climate.py", "hub/tests/test_climate.py"):
        violations, error = checker.check_file(REPO_ROOT / target)
        assert error is None, error
        assert not violations, [v.render(REPO_ROOT) for v in violations]


def test_no_body_temperature_sensing() -> None:
    """The contract forbids it, so the absence is asserted rather than assumed.

    A comfort model that quietly invented a skin temperature from a room sensor
    would be making a medical-sounding claim the hardware cannot support -- and
    it is exactly the kind of feature that arrives one helpful commit at a time.
    """
    source = CLIMATE_PY.read_text().lower()
    for forbidden in (
        "body_temp",
        "skin_temp",
        "core_temp",
        "body temperature sens",
        "thermopile",
        "mlx90614",
    ):
        # The module docstring says why it is not here; that mention is allowed
        # and is the only one.
        assert source.count(forbidden) <= 1, forbidden
    assert "no body-temperature sensing" in source

    tree = ast.parse(CLIMATE_PY.read_text())
    names = {
        node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
    } | {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    assert not [name for name in names if "body" in name.lower()]


def test_climate_actuates_loads_only_through_the_agent() -> None:
    """No module may reach past ``agent.command`` to switch something.

    The IR path is an API *action* rather than an entity command -- an IR blast
    has no state to read back, which is why the firmware exposes it that way and
    why this module has a verification loop at all. What must not exist is a
    call that switches a relay behind the agent's back, so the check is that the
    only ``send_command`` in the file is absent entirely.
    """
    source = CLIMATE_PY.read_text()
    assert "send_command" not in source
    assert "switch_command" not in source
    tree = ast.parse(source)
    services = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert "execute_service" in services, "the IR action is the only extra surface"
    assert "command" in services, "loads still go through agent.command"
