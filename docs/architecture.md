# Veyviz — Architecture

**Audience:** anyone about to write code in this repository, and anyone who has been
asked to change one of the rules below.

This document says what the layers are, what each one is allowed to know, and the five
rules that do not bend. For each rule it gives the failure it prevents — the thing that
actually goes wrong in a real house when the rule is broken — and the exact place the
rule is enforced in the code today. A rule with no enforcement point is a wish, and
wishes do not survive a deadline.

---

## 1. The stack

Five layers. Control flows down; measurement flows up. Nothing skips a layer, and the
cloud is never in the path of a light switch.

| Layer | What it is | What it knows | What it must never do |
|---|---|---|---|
| **Load** | The physical thing: a 3 kW geyser element, a 0.5 hp pump motor, an LED batten, a compressor. | Nothing. It is copper and heat. | — |
| **Device** | ESP32-C3 node: relay contacts, wall-switch inputs, a BL0940 meter, sensors. Speaks the ESPHome native API on the LAN. | Its own channels, its own sensors, its own interlocks. | Decide *when* a load should be on. Know that a hub exists. |
| **Hub** | Home Assistant on site. Every automation, schedule, threshold and alert. | Every device in the house, and the house's own history. | Depend on the internet to switch a relay. |
| **Cloud** | Remote access, alerting, fleet telemetry, backup, the tunnel. | Events the hub chooses to send. | Sit on the control path. |
| **App** | Phone client: display and command origination. | Whatever the hub or cloud shows it. | Hold policy. It is a window, not a brain. |

**The architectural promise:** *control never traverses the cloud.* On the house WiFi
the app talks to the hub on the LAN, and the hub talks to devices on the LAN. The cloud
is on the path only for remote access and alerts. When a customer says "it was slow",
the first question is which of those paths was actually in use.

### 1.1 Where the phases land

| Phase | Layer | State |
|---|---|---|
| 1 | Load + Device, simulated | **This repository, now.** `sim/` |
| 2 | Device, real | ESPHome firmware diffed against `device.entity_manifest()` |
| 3 | Hub | Automations; the `Controller` protocol in `sim/controller.py` is its socket |
| 4 | Cloud | Remote access, alerting, fleet |
| 5 | App | Phone client |
| 6 | Edge vision | Camera inference on the local box; frames never leave the house |

Phase 1 exists because a house is a terrible place to discover a bug. Every behaviour
above is developed against the simulator first: if it cannot be exercised in `sim/`,
it does not ship.

---

## 2. The five rules

### Rule 1 — All time is virtual. All randomness is seeded.

No `time.sleep()`, no `time.time()`, no `datetime.now()`, no bare `random.random()`.
Every instant comes from `sim.clock.VirtualClock`; every draw comes from a seeded
`random.Random`.

**What breaks without it.** Two things, and both are fatal to the point of the
simulator. A test that sleeps takes fifty-six real days to simulate the fifty-six-day
fridge-seal scenario, so nobody runs it, so the regression it would have caught ships.
A test that reads the host clock passes in the morning and fails at night — the
`daylight_no_lights` scenario is *about* the sun's position — and a suite that fails
for reasons unrelated to the change under review is a suite people learn to ignore.
Unseeded randomness has the same effect more slowly: a scenario that fails one run in
twenty gets re-run rather than read.

**Enforced by.**
- `sim/clock.py` — `VirtualClock` is the only source of time. It exports
  `WallClockBanned` for code that reaches past it, and raises if you try to advance the
  clock from inside a scheduled callback (schedule follow-up work with `clock.after()`).
- `sim/world/world.py` — `World.rng = random.Random(self.seed)`. Every stochastic part
  of the house draws from that one generator, and the seed comes from the scenario.
- `sim/devices/metering.py` — the BL0940's ADC noise uses
  `random.Random(_stable_seed(...))`, so two nodes have different noise and the same
  node has the same noise on every run.
- **`tools/check_no_wallclock.py`** — an AST pass over `sim/`, `hub/` and `tools/` that
  fails the build on any of the above, with a `file:line`. Run by `make lint`, and gated
  in CI. Under `sim/`, deliberate exceptions carry `# noqa: wallclock` on the line, so an
  exception is visible in the diff rather than buried in a config file.
- **The hub's allowance is narrower and the marker does not reach it.** Everything in
  `hub/` schedules on `agent.clock` / `agent.every()`, because a four-week appliance
  baseline that read wall time could only be tested in four weeks. The one class
  permitted to read the host clock is `veyviz_agent.clock.RealClock`, the adapter whose
  entire job is to be that boundary; `# noqa: wallclock` is *not* honoured under `hub/`,
  since a per-line opt-out would turn the ban into a suggestion and every use of it would
  be a timer nobody can test. CI self-tests both halves of that: a violating module in a
  scratch directory, and a violating hub module that carries the marker anyway.

### Rule 2 — A device makes no decisions.

A node's entire permitted intelligence is: the **wall-switch reflex**, the **pump
interlocks**, and the **relay restore policy**. Everything else is raw measurement
published to the API, and every *when* lives on the hub.

**What breaks without it.** Policy on a device is policy you have to reflash a wall
plate to change — which means a truck, a customer at home, and a live 230 V terminal
block. Policy split across a device and the hub is worse: two authorities on one
question, disagreeing at 2 a.m. with no log that shows which one won. The concrete
version: put the "turn the light on when the room is dark and occupied" lux threshold
in firmware and the first customer who says "300 lux is too dim in my kitchen" costs a
site visit. On the hub it costs a slider.

The three exceptions are exceptions because they must survive the hub being dead:

- The **wall-switch reflex** must work with the router off, the hub crashed and the
  internet out. That is the promise the product makes, and the only way to keep it is to
  put the reflex on the same chip as the relay.
- The **pump interlocks** protect the motor faster than a round trip can, and a dry-run
  burnout is a replacement pump, not a re-run.
- The **restore policy** decides what a relay does at boot, and at boot there is nobody
  to ask.

**Enforced by.**
- `sim/devices/base.py` — `WallSwitchInput` owns the reflex; `RelayChannel.on_boot`
  owns restore.
- `sim/devices/utility_node.py` — the dry-run and overflow interlocks, and nothing else.
- `sim/devices/presence_node.py` — publishes raw radar energies, target counts,
  distance and lux. No occupancy state machine, no dwell logic, no lux threshold.
- `sim/controller.py` — Phase 1 attaches `NullController`, deliberately. Every sim-only
  scenario therefore proves something about the *devices alone*: with no controller
  attached, nothing else could have acted.

### Rule 3 — A sensor outside its valid domain publishes `UNAVAILABLE`.

Never a guess, never the last known value, never zero standing in for "don't know".

**What breaks without it.** A guess propagates. An ultrasonic sensor reading 12 cm is
outside the JSN-SR04T's specified range, so the tank level derived from it is not a
low number, it is *not a number*. Publish it as 4 % and the hub starts the pump against
a tank that may be full. Publish the last known good value and a disconnected sensor
looks healthy forever, which is the failure mode that hides a fault for months. Publish
zero and every dashboard average is quietly wrong. `UNAVAILABLE` is the only reading
that lets the layer above choose to do nothing.

**Enforced by.**
- `sim/esphome_api.py` — `UNAVAILABLE` is a distinct sentinel, not `None` and not
  `float("nan")`, so it cannot be arithmetic'd into a plausible number by accident. An
  `APIClient` also invalidates its whole cache on a disconnect: after a drop every
  `state_of()` is `UNAVAILABLE`, because a cached value from before the link died is
  exactly the stale guess this rule bans.
- `sim/devices/utility_node.py` — below 20 cm or above 400 cm, `tank_distance`,
  `tank_level`, `tank_full` and `tank_empty` all go `UNAVAILABLE` together. The derived
  booleans go with the raw reading; a `tank_full` of `false` derived from an invalid
  distance is a guess wearing a boolean's clothes.
- `sim/devices/metering.py` — under `Waveform.MODIFIED_SINE` the BL0940 publishes
  `UNAVAILABLE` for voltage and power and keeps publishing current, because RMS voltage
  off a modified-sine inverter is not measurable by that part while the CT is still
  telling the truth.
- The counter-example, also enforced: `db_module.grid_voltage` reads `0.0` in an
  outage, not `UNAVAILABLE`. Zero volts on the mains side is a true measurement, not an
  unknown one, and the difference is the whole rule.

### Rule 4 — A device never knows the hub exists.

No device module imports a controller, a hub, or anything that decides. Devices import
`sim.clock`, `sim.esphome_api`, `sim.world` and each other.

**What breaks without it.** The moment a device can call the hub, somebody makes it —
"just for this one case" — and the failure that follows is invisible until the hub is
down, which is precisely when the device must work alone. It also destroys the Phase 2
proof: real firmware genuinely cannot reach into the hub's memory, so a simulator that
can is simulating a house that does not exist, and the scenarios it passes mean nothing.

**Enforced by.**
- The import graph. `sim/devices/*` imports no controller and no hub; the dependency
  points the other way, and `make lint` byte-compiles the tree so a cycle cannot hide.
- `sim/controller.py` — the hub's only socket into the simulation is
  `Controller.attach(world, clients)`. It receives `APIClient` objects: the same native
  API a real hub gets, and nothing more.
- `sim/harness.py` — commands to a device go through `device.api.send_command(...)`, and
  the harness refuses to command a node whose radio is down. There is no back door,
  because a back door would let a scenario "prove" a command arrived over a link that
  was not there.

### Rule 5 — Anything that heats, pumps or moves fails open.

A geyser, a pump, a motor or a barrier gets a **non-latching** relay and an
**`ALWAYS_OFF`** restore mode. There is no override. A second, softer tier
(`DEFAULT_OFF_LOADS`, which adds AC and the pooja lamp) defaults to `ALWAYS_OFF` but may
opt out by stating a reason in `allow_restore_on_power`.

**What breaks without it.** A bistable relay holds its contact through a power cut. Put
one on a 3 kW geyser element, let a KSEB cut arrive at 06:00 with the geyser on and the
house empty, and the element re-energises by itself when the supply returns — unattended,
with nobody expecting it. That is a fire and a lawsuit, and no amount of hub-side logic
prevents it, because the hub is booting too. The same shape kills someone slower with a
gate barrier that resumes travel into whatever moved under it during the outage.

This is also why the softer tier exists rather than a blanket ban. A pooja lamp that was
lit before a two-hour cut is expected to be lit after it; five watts of LED cannot ignite
anything. So the lamp carries a written reason in the house file, and the reason is in
the diff forever.

**Enforced by.**
- `sim/devices/base.py` — `FAIL_OPEN_LOADS = {GEYSER, PUMP, MOTOR, BARRIER}` and
  `RelayChannel.validate()`, which raises `UnsafeChannelConfig` at **construction time**
  for a latching relay or a restoring mode on one of them. Not at review time, not at
  runtime: the object cannot exist. The safety fields re-validate on assignment too, so
  a channel cannot be built correctly and then patched into an unsafe state.
- `sim/devices/base.py` — `power_loss()` drives every load off regardless of contact
  position and cancels pending hold timers and debounces; `boot()` re-drives from the
  contact. A consequence worth knowing when reading a scenario: during an outage
  `Load.on` is `False` even for a latching channel whose contact is closed. `Load.on`
  means *current is flowing*, not *the contact is closed*.
- `sim/world/house.py` — validates the same constraints when a house YAML is loaded, so
  a bad install config fails before a device is built.

---

## 3. Reading the enforcement yourself

```bash
make lint     # byte-compile sim/, hub/, cloud/ and tools/, then the wall-clock AST check (rule 1)
make test     # unit suites: rules 2, 3 and 5 have direct tests under sim/, hub/ and cloud/ tests
make sim      # every scenario, in virtual time (all five rules, in a house)
```

`make lint` applies rule 1 with two different profiles, because the rule has two different
reasons behind it. Under `sim/` and `hub/` every instant comes from an injected clock, so
that a fifty-six-day scenario runs in a second and a four-week baseline is testable at all.
Under `cloud/` the clock is genuinely real — a guest pass expires at a real instant — so
what is banned there is reading it *naively* (`datetime.now()` with no timezone against a
`timestamptz` column) and drawing anything an attacker must not guess from `random` rather
than `secrets`. `tools/check_no_wallclock.py` says which is which and why.

`make test` includes the cloud suite, which needs a real PostgreSQL and has no in-memory
fallback: the property it exists to prove is that a cross-tenant read is refused by
row-level security, and an engine without RLS would run it green while proving nothing.
`make pg-ready` says what to start.

The scenarios are the specification. `sim/scenarios/*.yaml` is where a rule stops being
prose and becomes something that can fail. `docs/simulation.md` explains how to write
one; `docs/phase-1-review.md` says which ones pass today and which are waiting on a hub,
and `docs/phase-4-review.md` sets out the cloud's isolation model and what it defers.
