# Veyviz

Home automation for Kerala houses, built so that the light still comes on when the
internet is out, the hub has crashed and the router is dead.

Veyviz is an **on-premises** system: ESP32-C3 nodes behind the wall plates, a hub in the
house that holds every automation decision, a phone client that talks to that hub over the
LAN, and a cloud that is on the path for remote access, alerting and billing — and for
nothing else. **Control never traverses the cloud.**

It is built for the conditions it will actually meet — daily KSEB cuts, modified-sine
inverters, monsoon humidity, telescopic tariff slabs, houses whose owners live abroad and
whose caretakers visit twice a week — and every part of it is developed against a
simulator first, because a house is a terrible place to discover a bug.

---

## Start here

```bash
make install     # three packages: pytest, pytest-cov, PyYAML
make sim         # run all 20 scenarios headless -- this is the specification executing
make test-sim    # 411 unit tests for the simulator
```

That is the whole first run. No hardware, no broker, no database, no network beyond pip.
If `make sim` is green, the virtual house behaves.

To get from there to *everything* green, see [From clone to a passing test
run](#from-clone-to-a-passing-test-run) below — the cloud needs PostgreSQL and the app
needs Node 22, and both say so before they fail.

---

## What runs where

Five layers — and edge vision beside the hub rather than in the stack, because it produces
events and decides nothing. Control flows down, measurement flows up, nothing skips a
layer, and the cloud is never in the path of a light switch.

| Layer | Where it runs | Tree | How it is gated |
|---|---|---|---|
| **Load** | copper and heat | — | physics in `sim/world/` |
| **Device** | ESP32-C3 behind the wall plate, ESPHome | `firmware/`, simulated by `sim/devices/` | `make lint-firmware`, `make entity-diff` |
| **Hub** | a box in the utility cupboard | `hub/` | `make test-hub`, `make sim` |
| **Cloud** | a server, multi-tenant, PostgreSQL with row-level security | `cloud/` | `make test-cloud` |
| **App** | the customer's phone, React Native | `app/` | `make typecheck-app`, `make test-app` |
| **Edge vision** | the same local box as the hub, or its own | `edge-vision/` | `make test-vision`, `make licence` |

The **simulator** (`sim/`) is not a layer. It is a virtual house — weather with a real
solar position, first-order room thermal and humidity, an electrical model with inrush and
inverter waveforms, tank hydraulics, occupancy — plus virtual ESP32-C3 nodes that expose
the same ESPHome native API the real firmware does. Everything above is developed against
it before it meets a house. **If it cannot be exercised in `sim/`, it does not ship.**

```
sim/            the simulator: virtual clock, native-API model, virtual nodes, physics
  scenarios/    the specification -- 20 YAML stories about the house, each asserting
                what must be true and saying in prose why
  world/        weather, thermal, electrical, water, occupancy; houses/ are the surveys
  tests/        411 unit tests

firmware/       ESPHome node configuration. packages/ is shared config, devices/ is one
                file per installed node (7 today)
hub/            the on-site brain: 22 agent modules -- rules, presence, house state,
                tariff, energy, climate, vitals, guardian, the local API, the LLM
                boundary. 756 tests. ha_config/ is the Home Assistant packaging
cloud/          multi-tenant service: identity, alerts, history, fleet, backup, billing,
                tunnel registry. Four SQL migrations, row-level security, 238 tests
app/            React Native client: connection layer, consumer shell, Business shell,
                installer mode, en/ml i18n. 335 tests
edge-vision/    on-premises camera inference: tracker, zones, retail and non-scan rules,
                clip recorder, and the AGPL licence gate. 259 tests

tools/          the wall-clock/determinism linter, the mutation check, the firmware
                validator, the firmware-vs-simulator entity diff, the flasher, the
                provisioning, calibration and hardware switch-over helpers, and the
                dev-stack entrypoint. 121 tests -- these are the tools that run
                against a customer's real house, so they are gated like a tree
docs/           architecture, simulation guide, field runbook, install survey, wiring and
                pinmap, tariff notes, calibration, ESPHome fidelity audit, phase reviews
```

---

## From clone to a passing test run

Three tiers, in order of what they cost you. Each one is a complete, honest answer — none
of them silently skips the thing it cannot run.

### 1. Python only — the simulator, the hub, edge vision

```bash
make install
make lint          # byte-compile + the wall-clock/determinism ban
make test-sim      # 411 tests
make test-tools    # 121 tests: provisioning, calibration, hardware switch-over
make test-hub      # 756 tests, plus the four `requires: [hub]` scenarios end to end
make test-vision   # 259 tests: pipeline, retail and non-scan rules, fixture accuracy
make sim           # all 20 scenarios
make mutation      # break each safety rule on a throwaway tree; the guarding
                   # scenario must go red
make licence       # no AGPL dependency, declared or installed  (see below)
```

### 2. Add PostgreSQL — the cloud

The cloud suite talks to a real PostgreSQL because **row-level security is the property
under test** and no in-memory engine has any. There is no SQLite fallback anywhere under
`cloud/tests`, deliberately: a suite that fell back would run green while proving nothing,
which is strictly worse than one that will not run at all.

```bash
docker compose up -d postgres
make install-cloud
VEYVIZ_PG_HOST=localhost VEYVIZ_PG_PORT=5433 make cloud-db test-cloud   # 238 tests
```

`make pg-ready` is a preflight on every cloud target: with no cluster running you get one
line telling you what to start, rather than forty connection errors and the last one.

### 3. Add Node 22 — the app

```bash
make install-app     # npm ci, from the lockfile
make typecheck-app   # tsc --noEmit -- the only thing that checks the .tsx screens
make test-app        # 335 tests
```

`tsc` and `jest` are separate on purpose. jest deliberately does not render the screens —
that would need an emulator — so the typecheck is the *only* check the `.tsx` files get,
and folding it into the test step is how it stops running.

### Then, all of it

```bash
make check     # everything CI runs, minus the two toolchains this repo does not
               # install for you (see the firmware section)
make coverage  # every floor, on every tree
```

2,120 tests across six suites. `make check` takes about eight minutes end to end and
`make coverage` about eighteen — most of both is the hub suite, which coverage tracing
roughly triples.

---

## `docker compose up`

```bash
docker compose up
```

Starts five containers: the **simulator** running a virtual house with nothing attached,
the **hub** running the real agent against a virtual house with its local API on `:8123`,
**PostgreSQL**, the **migration step**, and the **cloud** API on `:8080`.

```bash
docker compose logs -f sim          # the house talking, a virtual minute per real second
docker compose logs -f hub          # the same, with presence, rules and alerts on top
curl http://localhost:8080/healthz  # the cloud
```

The hub's API needs a token to be reachable from the host, and that is the API working
rather than the stack being broken: `ApiModule` allows unauthenticated reads **from
loopback only**, and a request arriving through a published Docker port comes from the
bridge gateway. So:

```bash
export VEYVIZ_API_TOKEN=$(openssl rand -hex 16)
docker compose up -d hub
curl -H "Authorization: Bearer $VEYVIZ_API_TOKEN" http://localhost:8123/api/v1/health
curl -H "Authorization: Bearer $VEYVIZ_API_TOKEN" http://localhost:8123/api/v1/state
```

There is no default token in `docker-compose.yml`, because a development token written
into a file in this repository is a development token in its git history — and auth
everybody already has is worse than none.

`make compose-check` asserts that a bare `up` really does start all three services, so the
headline is tested rather than remembered.

**Why there are two houses.** `sim/esphome_api.py` is an in-process model of the ESPHome
native API — the message surface, the entity semantics, the reconnect backoff — with no
socket anywhere in it. That is deliberate: what has to be faithful is what the hub *sees*,
and a hand-rolled wire protocol would be a second thing to keep true and the first to
drift. So a hub in one container cannot dial a simulator in another, and the two services
demonstrate two different claims instead of sharing one house. `sim` is the house with
**nothing** in charge of it — rule 2, running, with no hub present to help. `hub` is the
same house with a real agent commissioned off the same install survey.

Both run `tools/dev_stack.py`, which `make dev-stack-smoke` exercises in CI, so the command
lines in `docker-compose.yml` are ones that have been executed rather than ones that look
plausible.

To run the checks in a container instead of installing anything:

```bash
docker compose run --rm checks                     # lint, every Python suite, scenarios,
                                                   # mutation, the licence gate
docker compose run --rm checks make test-python    # unit suites only
```

That image has no Node and no ESPHome, so it runs `make test-python` rather than
`make test`, and the firmware checks stay on the host or in CI. It says so in the compose
file, next to the command, rather than failing halfway through a target whose name
promised everything.

---

## Firmware

The firmware needs one more thing installed — ESPHome, in its own venv, because the
simulator must stay runnable without a compiler toolchain:

```bash
make firmware-toolchain          # .venv-esphome, pinned ESPHome
make lint-firmware               # every device config validates
make entity-diff                 # firmware entity names == the simulator's
make flash DEVICE=sw-living      # build and flash one named board
```

`make entity-diff` is the acceptance test for the firmware phase. ESPHome has no
`object_id:` key, so an entity's **name is its wire identity** — and every hub rule is
written against the simulator's names. If the two sets ever differ, the firmware is right
and the simulator is what changes.

`tools/flash.sh` never lets ESPHome pick the target. Every module in a house runs the same
chip and looks identical on the bench; picking the wrong line in a discovery menu puts the
gate barrier's firmware on the geyser contactor.

---

## Field tooling

Three tools run against a customer's actual house rather than against the simulator, so
they are gated with the same seriousness as a tree: `make test-tools`, 121 tests.

```bash
make provision ARGS="mint --help"    # QR code -> device AP -> WiFi -> hub adopts -> room
make calibrate ARGS=bl0940           # docs/calibration.md, made executable
make hardware                        # what mode this checkout is in, and from where
make hardware ARGS=check             # the preflight before switching to real devices
make hardware ARGS=enable            # switch this checkout to real hardware
```

Each script's own `--help` is its documentation; the targets exist so `make help` can
point at them. `provision.py` measures itself against a two-minute-per-device budget and
exits non-zero if it overruns, because a budget nobody measures is a wish.

---

## What the gates actually prove

A green tick is only worth what the check behind it can catch, so several of these are
gates on the gates.

| Target | What it proves |
|---|---|
| `make sim` | All 20 scenarios hold. A failure prints the virtual timestamp, what was expected, what was observed, the stated reason it was supposed to be true, and the last fifteen things that happened in the house |
| `make mutation` | Each of the 7 safety rules is deliberately broken on a throwaway copy of the tree, and the scenario guarding it **has to go red**. A green test that cannot go red retires your attention without buying anything |
| `make lint` | Nothing under `sim/`, `hub/` or `cloud/` reaches for the wall clock or unseeded randomness. CI additionally proves the linter still *rejects* a violating file — in all three profiles, and in both directions for the cloud's |
| `make lint-firmware` | Every device config compiles under real ESPHome schema validation, and no device file has escaped the entity diff. CI feeds it an impossible pin and fails if it passes |
| `make entity-diff` | All 7 device types expose an identical entity set to their simulated counterparts |
| `make test-cloud` | Cross-tenant reads are refused **by PostgreSQL**, through row-level security, not by an application filter somebody can forget |
| `make test-tools` | The provisioning, calibration and hardware switch-over tools still refuse what they must refuse — a tool that computes a beautiful wrong constant is worse than no tool, because it puts a signature on the error |
| `make licence` | No AGPL package is declared anywhere in the tree — commented-out optionals included — or installed in this environment |
| `make dev-stack-smoke` | The commands `docker-compose.yml` runs actually start |
| `make compose-check` | `docker compose up` really does start the hub, the cloud and the simulator |
| `make coverage` | Five floors, and three of them gate individual modules as well as a package total — a total is exactly what a well-covered majority hides a neglected module behind |

### The licence gate is a commercial constraint

`make licence` fails the build on any AGPL-licensed dependency, and it is the one gate
whose failure is a business decision rather than a bug.

Veyviz installs this software on hardware in a customer's house. That is distribution, and
AGPL-3.0 section 13 then reaches the entire work the AGPL component is combined with. The
two honest outcomes of shipping one AGPL model wrapper — and the obvious object detector
to reach for is exactly one — are open-sourcing this repository or buying a per-deployment
enterprise licence. Neither should ever begin with somebody typing `pip install` on a
Friday. It is why the shipped detector is RF-DETR (Apache-2.0).

The gate reads installed package metadata rather than trusting a list, and separately
parses every `requirements*.txt` in the repository including commented-out lines — because
commenting a dependency out does not make it acceptable, it just hides it from the reader
who uncomments it at 9pm on a site visit. CI proves the gate still fires, on a declared
dependency and on an installed distribution, and still *passes* a clean environment.

---

## The rules that do not bend

1. **All time is virtual; all randomness is seeded.** No sleeps, no wall clock. Fifty-six
   simulated days run in seconds and reproduce exactly. Enforced by
   `tools/check_no_wallclock.py` in `make lint` across `sim/`, `hub/` and `cloud/` — three
   profiles, because the cloud legitimately *is* the real world's clock and banning
   `datetime.now()` there would be cargo cult; what it bans instead is the *naive* one,
   `time.sleep()` on a request path, and `random` for anything an attacker must not guess.
   The hub's allowance is the narrowest: one class, `veyviz_agent.clock.RealClock`, and
   `# noqa: wallclock` does not buy an exemption there.
2. **A device makes no decisions.** Its entire permitted intelligence is the wall-switch
   reflex, the pump interlocks and the relay restore policy — the three things that must
   survive the hub being dead. Every *when* lives on the hub, where it can be changed
   without a truck.
3. **A sensor outside its valid domain publishes `UNAVAILABLE`.** Never a guess, never a
   stale value, never zero standing in for "don't know". Silence beats a wrong number.
4. **A device never knows the hub exists.** Real firmware cannot reach into the hub's
   memory, so neither can the simulator. The hub is handed the world object and throws it
   away: `_ForbiddenWorld` makes reading physics directly raise instead of pass.
5. **Anything that heats, pumps or moves fails open.** Geyser, pump, motor and barrier get
   a non-latching relay and an `ALWAYS_OFF` restore mode, refused at construction time. A
   3 kW element must never re-energise itself when the power comes back.

And one more that the later phases turn on:

6. **Control never traverses the cloud.** On house WiFi the app talks to the hub on the
   LAN and the hub talks to devices on the LAN.
   `hub/tests/test_api.py::test_no_control_path_touches_cloud` traces the control path
   with `sys.settrace` and fails if a single frame in it belongs to `veyviz_agent.cloud`,
   `socket`, `ssl`, `http.client` or `urllib` — and separately blocks `veyviz_agent.cloud`
   from importing at all while it runs, so a lazily imported dependency is caught rather
   than excused.

Why each rule exists, and where each one is enforced in code, is in
[`docs/architecture.md`](docs/architecture.md).

---

## The phases

| Phase | Deliverable | State |
|---|---|---|
| **1. Simulator** | Virtual house, virtual nodes, scenario harness | Done. 20 scenarios, 411 tests |
| **2. Firmware** | ESPHome configs for each node | Done. 7 devices, entity diff clean |
| **3. Hub** | On-site automation: every decision, schedule and alert | Done. 756 tests; `VEYVIZ_REQUIRE_ALL=1 make sim` passes, so no scenario is PENDING |
| **4. Cloud** | Remote access, alerting, fleet, backup, billing | Done. 238 tests against real PostgreSQL RLS |
| **5. App** | Phone client: display and command origination only | Done. 335 tests, `tsc` clean. Needs a native RN project (`android/`, `ios/`) before it runs on a handset |
| **6. Edge vision** | Camera inference on the local box; frames never leave the house | Done. 259 tests. Accuracy figures are from **synthetic** fixtures — see §0 of the phase-6 review before quoting any of them |
| **7. Tooling** | One `make` surface over all of it, CI that gates every phase, a compose stack that comes up | Done. This is what you are reading |

---

## Documentation

| Document | What it is |
|---|---|
| [`docs/architecture.md`](docs/architecture.md) | The layers, the rules, and where each one is enforced |
| [`docs/simulation.md`](docs/simulation.md) | Writing scenarios: the full action and assertion reference, adding a device |
| [`docs/runbook.md`](docs/runbook.md) | Field failure runbook for support and technicians |
| [`docs/install-survey.md`](docs/install-survey.md) | Pre-quote site survey — the document the hub commissions itself from |
| [`docs/wiring-and-pinmap.md`](docs/wiring-and-pinmap.md) | Board pinouts and wiring |
| [`docs/calibration.md`](docs/calibration.md) | Bench calibration procedure |
| [`docs/esphome-fidelity.md`](docs/esphome-fidelity.md) | Audit of the simulated native API against real ESPHome |
| [`docs/hardware-switch.md`](docs/hardware-switch.md) | Moving a site from simulated devices to real ones |
| [`docs/kseb-tariff.md`](docs/kseb-tariff.md) | Kerala's telescopic tariff, for the energy features |
| Phase reviews: [1](docs/phase-1-review.md), [2](docs/phase-2-review.md), [4](docs/phase-4-review.md), [5](docs/phase-5-review.md), [6](docs/phase-6-review.md) | Written after each phase, against the files that exist: what was delivered, what was **not**, and what is still unproven. There is no phase-3 review; the hub's account of itself is its 756 tests and the four scenarios it turns green |

---

## Where to be careful

Written down here rather than discovered later.

- **The vision accuracy numbers are synthetic.** Coloured rectangles on a grey background,
  found by a colour search. They say the correlator does the right thing with imperfect
  detections; they say nothing about detection on real footage. `docs/phase-6-review.md` §0.
- **The app has no native project yet.** `android/` and `ios/` do not exist, so `npx
  react-native run-android` has nothing to do. Nothing in the test suite depends on them,
  which is why the suite is honest about running on a CI box with no emulator.
- **`docker compose up` runs two virtual houses**, not one shared one — see the section
  above for why. It is a development stack; a real hub talks to real nodes.
- **PostgreSQL, not SQLite, for the cloud — always.** If you find yourself adding a
  fallback so the suite runs somewhere, you are removing the only thing it tests.
- **The hub's local API refuses a non-loopback caller without a token.** That is the rule,
  not a bug: see the `docker compose up` section. If you are getting 401 from the app, the
  question is which interface the request came in on.
