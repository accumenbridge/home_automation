# Veyviz

Home automation for Kerala houses, built so that the light still comes on when the
internet is out, the hub has crashed and the router is dead.

Veyviz is an on-premises system: ESP32-C3 nodes behind the wall plates, a hub in the
house that holds every automation decision, and a cloud that is on the path for remote
access and alerts and for nothing else. **Control never traverses the cloud.**

It is built for the conditions it will actually meet — daily KSEB cuts, modified-sine
inverters, monsoon humidity, houses whose owners live abroad and whose caretakers visit
twice a week — and it is developed against a simulator first, because a house is a
terrible place to discover a bug.

---

## What is in this repository right now

**Phase 1: a complete virtual house.** Physics — weather with a real solar position,
first-order room thermal and humidity, an electrical model with inrush and inverter
waveforms, tank hydraulics, occupancy — and virtual ESP32-C3 nodes that expose the same
ESPHome native API the real firmware will. On top of that sits a scenario harness: YAML
stories about the house, run on a deterministic virtual clock, that assert what must be
true and say *why* in prose.

No hardware is required to run any of it. `make sim` is the specification executing.

```
sim/            the simulator: clock, native API, virtual devices, world physics
  scenarios/    the specification — one YAML story per behaviour that must hold
  tests/        unit tests for every module
tools/          developer tooling: the wall-clock/determinism linter, the
                mutation check, the firmware validator, the firmware-vs-simulator
                entity diff, and the flasher
docs/           architecture, simulation guide, field runbook, install survey,
                wiring and pinmap, tariff notes, calibration, ESPHome fidelity audit
firmware/       ESPHome node configuration: packages/ is the shared config,
                devices/ is one file per installed node
hub/            on-site automation                              (Phase 3)
cloud/          remote access, alerting, fleet telemetry        (Phase 4)
app/            phone client                                    (Phase 5)
edge-vision/    on-premises camera inference                    (Phase 6)
```

---

## Quickstart

Python 3.11. Nothing else — no broker, no database, no hardware, no network beyond pip.

```bash
make install    # pytest, pytest-cov, PyYAML
make sim        # run every scenario headless; exits non-zero if any fails
make test       # unit suites: simulator and hub
```

Then:

```bash
make test-sim                                 # simulator only
make test-hub                                 # hub agent only, scenarios included
make lint                                     # byte-compile + the wall-clock ban
make coverage                                 # both suites, with the coverage floors
make mutation                                 # prove the safety scenarios can fail
make check                                    # everything CI runs
python -m sim.runner --list                   # what scenarios exist
python -m sim.runner --scenario tank_overflow_prevention -v
```

The firmware needs one more thing installed — ESPHome, in its own venv, because the
simulator must stay runnable without a compiler toolchain:

```bash
make firmware-toolchain                       # .venv-esphome, pinned ESPHome
make lint-firmware                            # every device config validates
make entity-diff                              # firmware entity names == the simulator's
make flash DEVICE=sw-living                   # build and flash one named board
```

`make entity-diff` is the acceptance test for the firmware phase. ESPHome has no
`object_id:` key, so an entity's name *is* its wire identity — and every hub rule is
written against the simulator's names. If the two sets ever differ, the firmware is
right and the simulator is what changes.

Or in a container, with nothing installed locally:

```bash
docker compose run --rm sim
```

A scenario that fails prints the virtual timestamp, what was expected, what was observed,
the stated reason it was supposed to be true, and the last fifteen things that happened in
the house — enough to diagnose without opening the YAML.

---

## The rules that do not bend

1. **All time is virtual; all randomness is seeded.** No sleeps, no wall clock. Fifty-six
   simulated days run in seconds and reproduce exactly. Enforced by
   `tools/check_no_wallclock.py` in `make lint`, across `sim/` and `hub/` alike — the hub
   schedules on the clock it was handed, and the one class permitted to read the host's
   is `veyviz_agent.clock.RealClock`.
2. **A device makes no decisions.** Its entire permitted intelligence is the wall-switch
   reflex, the pump interlocks and the relay restore policy — the three things that must
   survive the hub being dead. Every *when* lives on the hub, where it can be changed
   without a truck.
3. **A sensor outside its valid domain publishes `UNAVAILABLE`.** Never a guess, never a
   stale value, never zero standing in for "don't know".
4. **A device never knows the hub exists.** Real firmware cannot reach into the hub's
   memory, so neither can the simulator.
5. **Anything that heats, pumps or moves fails open.** Geyser, pump, motor and barrier get
   a non-latching relay and an `ALWAYS_OFF` restore mode, refused at construction time. A
   3 kW element must never re-energise itself when the power comes back.

Why each rule exists, and where each one is enforced in code, is in
[`docs/architecture.md`](docs/architecture.md).

---

## Documentation

| Document | What it is |
|---|---|
| [`docs/architecture.md`](docs/architecture.md) | The layers, the five rules, and where each is enforced |
| [`docs/simulation.md`](docs/simulation.md) | Writing scenarios, the full action and assertion reference, adding a device |
| [`docs/phase-1-review.md`](docs/phase-1-review.md) | What Phase 1 delivers, scenario status, what is deliberately not built |
| [`docs/runbook.md`](docs/runbook.md) | Field failure runbook for support and technicians |
| [`docs/install-survey.md`](docs/install-survey.md) | Pre-quote site survey |
| [`docs/wiring-and-pinmap.md`](docs/wiring-and-pinmap.md) | Board pinouts and wiring |
| [`docs/esphome-fidelity.md`](docs/esphome-fidelity.md) | Audit of the simulated API against real ESPHome |
| [`docs/calibration.md`](docs/calibration.md) | Bench calibration procedure |
| [`docs/kseb-tariff.md`](docs/kseb-tariff.md) | Kerala tariff structure, for the energy features |

---

## The phase plan

| Phase | Deliverable | Gate to the next phase |
|---|---|---|
| **1. Simulator** | Virtual house, virtual nodes, scenario harness, the sim-only scenarios green. | `make check` passes; every hub-dependent scenario is written and PENDING. |
| **2. Firmware** | Real ESPHome configs for each node. | The compiled entity list diffs clean against `device.entity_manifest()`, and a bench unit reproduces the simulated behaviour. |
| **3. Hub** | On-site automation: every decision, schedule and alert. Plugs into `sim/controller.py`'s `Controller` protocol, so it is developed against the simulator before it meets a house. | `VEYVIZ_REQUIRE_ALL=1 make sim` passes — the hub-dependent scenarios stop being PENDING. |
| **4. Cloud** | Remote access, alerting, fleet telemetry, backup. | A house works completely with the cloud unreachable. |
| **5. App** | Phone client: display and command origination only. | Local control on house WiFi never touches the internet. |
| **6. Edge vision** | Camera inference on the local box. Frames never leave the house; only events do. | — |

Phases 3–6 have commented service definitions waiting in `docker-compose.yml`, so adding
the hub is uncommenting a block and writing its Dockerfile, not redesigning the topology
under time pressure.
