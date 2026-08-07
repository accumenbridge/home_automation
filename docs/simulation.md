# Veyviz — The Simulator

**Audience:** anyone writing a scenario, adding a virtual device, or trying to work out
why a scenario failed.

The simulator is not a mock. It is a physical model of a house — thermal, electrical,
hydraulic, solar and human — with virtual ESP32-C3 nodes bolted onto it that expose the
same ESPHome native API the real firmware will. A scenario is a story told against that
house, and the assertions in it are the specification. If a behaviour cannot be
exercised here, it does not ship.

```
sim/
  clock.py          VirtualClock: the only source of time in the system
  esphome_api.py    APIServer / APIClient / Entity / UNAVAILABLE
  controller.py     the Controller protocol; Phase 3's hub plugs in here
  devices/          virtual nodes, one module per product
  world/            physics: weather, thermal, electrical, water, occupancy
  world/houses/     house configs (default, vacant, guardian-hub_visitors, society_gate)
  harness.py        scenario loading, the action registry, assertion evaluation
  runner.py         `python -m sim.runner` — what `make sim` runs
  scenarios/        the specification, one YAML file per story
  tests/            unit tests for everything above
```

---

## 1. Writing a scenario

One file per scenario, under `sim/scenarios/`. **The file stem is the scenario name**
and the `name:` field must match it — the runner selects by stem, so the two have to
agree or `--scenario` finds nothing.

```yaml
name: geyser_left_on_during_outage
description: A geyser must never re-energise itself when power returns.
house: default            # file stem under sim/world/houses/; default "default"
start: "2025-06-01 05:00" # optional; defaults to DEFAULT_START (2025-06-01 00:00 IST)
tick: 1                   # seconds of virtual time per physics step
seed: 0                   # seeds World.rng; the same seed is the same run, always
requires: []              # ["hub"] marks the scenario PENDING until Phase 3
overrides:                # optional deep-merge into the house config
  weather: {temp_max: 38}
timeline:
  - at: "06:00"
    action: switch.turn_on
    target: geyser
  - at: "06:30"
    action: power.outage
  - at: "08:00"
    action: power.restore
assertions:
  - at: "08:01"
    entity: geyser
    state: "off"
    because: "ALWAYS_OFF restore policy — a 3 kW element must never self-start"
```

### 1.1 Rules the loader enforces before the clock moves

Everything is validated up front, because a typo discovered eight simulated weeks into a
run is a typo discovered too late.

- **`because:` is mandatory** on every assertion. An assertion with no stated reason is
  not a specification; it is a number somebody observed once and froze. A missing
  `because` is a load error.
- **A scenario with no assertions will not load.** A test that cannot fail is not a test.
- Unknown top-level keys, unknown actions, misspelled action parameters, unknown
  `requires:` values, bad time expressions and unresolvable entity references are all
  load errors that name the offender and list the valid alternatives.
- Predicates are checked against the subject: `entity: geyser, count: 1` is rejected as
  meaningless rather than silently ignored, because an ignored predicate is an assertion
  that cannot fail.
- `approx:` without `tol:` is an error — an approximate comparison with an unstated
  tolerance is an exact one wearing a disguise.

### 1.2 How time in a scenario works

Timeline entries and assertions are merged into **one time-ordered schedule** and run on
the virtual clock. An assertion written `at: "08:01"` is evaluated at exactly 08:01 of
virtual time, against the house as it actually is at that instant — not re-derived at the
end of the run from a log. At the same instant the timeline runs first, so an action at
08:01 happens, and then the assertion at 08:01 reads the house after it.

`at:` accepts everything `sim.clock.parse_when` accepts:

| Form | Means |
|---|---|
| `"06:00"`, `"06:00:30"` | the next occurrence of that clock time at or after the previous entry |
| `"+90s"`, `"+5m"`, `"+2h"` | relative to the previous entry **in the same block** |
| `"D14 06:00"` | 06:00 on day 14 **of the scenario** (day 1 is the start day) |
| `"2025-06-03T06:00:00"` | absolute ISO timestamp |
| a bare number | that many seconds after the previous entry |

Relative times run a separate cursor through the timeline and through the assertions, so
`+90s` in an assertion means ninety seconds after the previous *assertion*, not after the
previous action.

### 1.3 Referring to things

**`entity:`** resolves three ways, tried in order:

1. a **load alias** from the house config — `geyser` resolves to the device and entity
   that drives that load;
2. an explicit **`device.entity`** — `db.meter_a_voltage`;
3. a bare **object_id** if exactly one device in the house has it — `tank_level`.

A bare object_id that several devices carry is an error listing the candidates. `relay1`
exists on every switch module in the house, and silently taking the first match would
make an assertion about the wrong room read as a pass.

**`world:`** takes a dotted path into the world model, e.g. `rooms.bed1.temperature`,
`tank.level_pct`, `grid.voltage`.

---

## 2. Action reference

Every action logs an event before it runs, so the event tail printed beside a failure
reads back as the story the scenario was telling. `target:`/`which:`/`who:` values are the
names used in the house YAML.

### Switching

| Action | Parameters | What it does |
|---|---|---|
| `switch.turn_on` | `target` | Command a switch entity on, over the API. |
| `switch.turn_off` | `target` | Command a switch entity off. |
| `switch.toggle` | `target` | Toggle a switch entity. |
| `device.entity_command` | `device`, `entity`, `**command` | Send an arbitrary domain command to one entity. |
| `wall.flip` | `target`, `times=1`, `interval="300ms"` | Move a wall switch physically, `times` times, `interval` apart. |

`switch.*` and `device.entity_command` go through the node's radio and **fail if the
radio is down**. That is deliberate: only the wall switch reaches a node with no network,
and a harness that reached past the radio would let a scenario "prove" a command arrived
over a link that was not there.

`wall.flip` advances time between flips and once after the last one, so the GPIO debounce
has settled by the time the action returns. An `interval` shorter than the debounce
coalesces the edges — which is exactly what a bouncing switch does, and how the
triple-flip hold gesture is exercised.

### Power

| Action | Parameters | What it does |
|---|---|---|
| `power.outage` | — | KSEB cut: the whole house loses the utility supply. |
| `power.restore` | — | The supply comes back. |
| `power.inverter_on` | — | Bring the inverter online to carry the house. |
| `power.inverter_off` | — | Take the inverter off line. |
| `device.power_loss` | `target` | Cut one node's own supply — its MCB tripped, the house is fine. |
| `device.power_restore` | `target` | Give that node its supply back. |
| `device.reboot` | `target`, `reason="scenario"` | Warm-restart a node with its supply up. |

The nodes are powered from the circuits they switch, so `power.outage` takes the ESP32s
with it. That is the whole reason a post-outage relay policy exists. `target` accepts
`"all"`.

### Network

| Action | Parameters | What it does |
|---|---|---|
| `wifi.drop` | `target="all"`, `duration=None`, `reason="ap lost"` | Lose the radio; with `duration`, it comes back by itself. |
| `wifi.restore` | `target="all"` | The radio comes back. |

### People

| Action | Parameters | What it does |
|---|---|---|
| `person.arrive` | `who`, `room` | Somebody comes into the house, into `room`. |
| `person.leave` | `who` | Somebody leaves the house entirely. |
| `person.move` | `who`, `to` | Somebody walks to another room. |
| `person.stationary` | `who` | Mark the instant they stopped moving. |
| `person.stir` | `who` | They move about without leaving the room. |
| `nfc.tap` | `who` | A caretaker taps in; the second tap closes the visit and logs its duration. |

`person.stationary` is what makes the mmWave-vs-PIR distinction testable: a PIR goes
quiet after its hold with no motion, while the radar keeps holding presence on a person
sitting perfectly still.

### House fabric and environment

| Action | Parameters | What it does |
|---|---|---|
| `door.open` / `door.close` | `which` | Open or close a door, by aperture name or by room. |
| `window.open` / `window.close` | `which` | Open or close a window. |
| `weather.set` | `temperature`, `humidity`, `cloud_cover` | Pin outdoor conditions until cleared. |
| `weather.clear` | — | Release every pinned reading back to the diurnal model. |

### Water

| Action | Parameters | What it does |
|---|---|---|
| `tank.set_level` | `pct` | Set the overhead tank's contents, as a percentage. |
| `tank.draw` | `lpm` | Household consumption from the tank, litres per minute. |
| `tank.source_dry` | — | The sump runs out — there is nothing for the pump to lift. |
| `tank.source_refill` | — | The sump has water again. |

### Air conditioning (over IR, open loop)

| Action | Parameters | What it does |
|---|---|---|
| `ac.command` | `target`, `power`, `mode`, `setpoint`, `fan` | Command an AC through the presence node's IR blaster. |
| `ir.block` | `target` | Obstruct the blaster's line of sight to that unit. |
| `ir.unblock` | `target` | Clear the line of sight. |

`ac.command` is routed through the presence node in the AC's room rather than poked into
the unit directly, because the interesting failure — a blocked blaster, a command that
vanishes with nothing to say so — lives in exactly that link. A blocked IR command changes
*nothing* and reports *nothing*; the only evidence is the power the AC is not drawing.

### Gate

| Action | Parameters | What it does |
|---|---|---|
| `gate.present_tag` | `uid`, `target=None` | Hold a fob against the reader. |
| `gate.loop` | `occupied`, `target=None` | A vehicle rolls onto or off the inductive loop. |
| `gate.photocell` | `blocked=None`, `target=None` | Force the safety beam, or hand it back to the gateway. |

`target` may be omitted when the house has exactly one gate node.

### Faults and bookkeeping

| Action | Parameters | What it does |
|---|---|---|
| `load.degrade` | `target`, `health` | Age a load — a worn door seal, a tired motor. `1.0` is new. |
| `sensor.fault` | `device`, `entity`, `mode` | Break a sensor: `out_of_range`, `stuck`, `disconnect`, or empty to clear. |
| `log.mark` | `text` | Write a note into the event log, to make a failure readable. |

---

## 3. Assertion reference

Every assertion has an `at:`, exactly one **subject**, at least one **predicate**, and a
`because:`.

### Subjects

| Subject | Reads | Example |
|---|---|---|
| `entity` | the published state of an entity, as the hub would see it | `entity: db.meter_a_voltage` |
| `world` | a dotted path into the physical model | `world: "rooms.bed1.temperature"` |
| `event` | the world event log | `event: pump.dry_run_blocked` |
| `metric` | a named metric computed from observed history | `metric: "duty_cycle_change:fridge"` |
| `alert` | alerts raised by the attached controller (`requires: [hub]`) | `alert: intruder` |

### Predicates

| Predicate | Valid on | Means |
|---|---|---|
| `state` | `entity`, `world` | equals this value (`"on"`/`"off"`/`true`/a number/a string) |
| `unavailable` | `entity` | is (or is not) `UNAVAILABLE` |
| `available` | `entity` | is not (or is) `UNAVAILABLE` |
| `min` | all subjects | `>=` this number; on `event`/`alert`, a count |
| `max` | all subjects | `<=` this number; on `event`/`alert`, a count |
| `approx` + `tol` | `entity`, `world`, `metric` | within `tol` of this number |
| `count` | `event`, `alert` | exactly this many occurrences |
| `never` | `event`, `alert` | did not happen at all |
| `where` | `event`, `alert` | filter on the event's fields |

A `state`, `min`, `max` or `approx` check against an `UNAVAILABLE` reading **fails**, and
says so: unavailable is not a number, and a bound cannot be checked against it.

### The forms, in practice

```yaml
- {at: "08:01", entity: geyser, state: "off", because: "..."}
- {at: "08:01", entity: db.meter_a_voltage, unavailable: true, because: "..."}
- {at: "12:00", entity: presence_living.illuminance, min: 300, because: "..."}
- {at: "12:00", world: "rooms.bed1.temperature", max: 26.0, because: "..."}
- {at: "08:00", event: pump.dry_run_blocked, count: 1, because: "..."}
- {at: "08:00", event: relay.changed, never: true, where: {load: geyser}, because: "..."}
- {at: "D56 00:00", metric: "duty_cycle_change:fridge", min: 0.20, because: "..."}
- {at: "07:00", alert: intruder, count: 0, because: "..."}     # requires: [hub]
```

### Metrics

`metric:` is `<name>:<load>` or `<name>:<load>:<window>`, where the window is a duration
such as `7d` or `24h`.

| Metric | Returns |
|---|---|
| `duty_cycle_change:<load>` | fractional rise in measured duty against the run's first window (default 7 d). `0.20` = "running 20 % longer than in week one". |
| `cycles_per_hour:<load>` | compressor starts per hour over the trailing window (default 24 h). |
| `energy_kwh:<load>` | energy consumed over the window, or the whole run. |
| `runtime_s:<load>` | seconds the load actually ran. |

Every metric is computed by `MetricRecorder` from **observed** counters sampled hourly —
never from the parameter that generated the behaviour. A duty-cycle baseline read back out
of the number that produced the duty proves only that the number exists; measuring it from
recorded runtime is the same arithmetic the hub will do against a real fridge.

### Reading a failure

```
FAIL geyser_left_on_during_outage
  at        2025-06-01 08:01:00.000000 (IST)
  expected  entity 'geyser' (db.relay1) state == off
  observed  on
  because   ALWAYS_OFF restore policy — a 3 kW element must never self-start
  last 15 world events:
    ...
```

Scenario, virtual timestamp, expected, observed, the stated reason, and the last fifteen
things that happened in the house. You should not have to open the YAML to know what broke.

---

## 4. The clock, and why no test may touch wall time

`sim/clock.py` is an event-queue simulator. `VirtualClock` holds an elapsed-seconds
counter and a heap of pending callbacks; `advance(seconds)` or `advance_to(when)` walks
the counter forward, firing everything due on the way in timestamp order, in steps no
larger than `max_step` (the scenario's `tick`). Nothing blocks. Fifty-six simulated days
take a few seconds of real time.

```python
clock = VirtualClock(start=DEFAULT_START, max_step=1.0)
clock.after(90, callback)                 # once, 90 s from now
handle = clock.every(1.0, tick)           # repeating; handle.cancel() stops it
clock.advance(3600)                       # an hour passes
clock.advance_to("D2 06:00")              # to 06:00 on day 2 of the scenario
clock.now                                 # tz-aware datetime (IST)
clock.monotonic                           # elapsed virtual seconds
```

Two behaviours worth knowing before you debug something surprising:

- **Advancing the clock from inside a scheduled callback raises.** Re-entrant time travel
  would let a callback observe a state that never existed. Schedule follow-up work with
  `clock.after()`.
- `after`, `every` and `advance` reject NaN, infinity and negative values, including a
  negative `first_delay`.

**Why no test may read the host clock.** A scenario is a claim about a house that must be
reproducible on any machine on any day, or it is worthless as a gate:

- **Speed.** `fridge_seal_degradation_over_8_weeks` covers fifty-six days and must finish
  in under ten seconds. With real sleeps it would take fifty-six days.
- **Determinism.** `daylight_no_lights` depends on the sun's elevation. Run it against the
  host clock and it passes at noon and fails at midnight, and a suite that fails for
  reasons unrelated to the change under review is a suite people learn to ignore.
- **Reproducibility.** A failure has to be re-runnable. Same seed, same start, same
  result — otherwise "it failed in CI once" becomes something you re-run instead of read.

This is enforced, not merely requested: `tools/check_no_wallclock.py` parses every module
under `sim/`, `hub/` and `tools/` with `ast` and fails the build on `time.sleep`,
`time.time`, `time.monotonic`, `datetime.now`, `datetime.utcnow`, `date.today`, or a call
into the shared `random` module that is not a seeded `random.Random(seed)`. It resolves
import aliases, so `import time as t; t.sleep(1)` is caught too. `make lint` runs it. A
genuine exception under `sim/` carries `# noqa: wallclock` on the line, so it shows up in
review. Under `hub/` there is no such hatch: the only code allowed to read the host clock
is `veyviz_agent.clock.RealClock`, and everything else runs on the clock the agent was
handed — which under the harness is this simulator's `VirtualClock`.

**Where randomness comes from.** `World.rng` is a `random.Random` seeded from the
scenario's `seed:`. Sensor noise, occupancy jitter and anything else stochastic draws from
it or from a generator seeded deterministically off the device name. Same scenario, same
numbers, every time, on every machine.

---

## 5. Adding a new virtual device

A device is one module under `sim/devices/`, one entry in the type registry, one block in
a house YAML, and a test file. Nothing else.

**1. Subclass `VirtualDevice`.** Register entities through the helpers in
`sim/devices/common.py` rather than calling `api.add` directly: they check that ESPHome
would derive the frozen object_id back out of the friendly name, which is the check
Phase 2's manifest diff depends on.

```python
from sim.devices.base import LoadKind, RelayChannel, RelayKind, VirtualDevice
from sim.devices.common import add_binary_sensor, resolve_tick_period


class VirtualDoorbellNode(VirtualDevice):
    """One button, one chime relay, one camera trigger."""

    device_type = "doorbell"

    def build_entities(self) -> None:
        # Runs once, before the first boot. Build the whole entity set here --
        # every GPIO on the PCB, whether or not this install used it.
        self.button_entity = add_binary_sensor(
            self.api, "button_pressed", "Button Pressed", "occupancy"
        )
        self.chime = self.add_channel(
            RelayChannel(
                index=1,
                object_id="relay1",
                name="Relay1",
                load="chime",
                load_kind=LoadKind.LIGHT,
                relay_kind=RelayKind.LATCHING,
            )
        )
        # Sample with the world, not once a second: an eight-week scenario runs
        # its physics in 300 s steps and a faster node only re-reads it.
        self.tick_period = resolve_tick_period(self)

    def on_tick(self, dt: float) -> None:
        # Integrate physics and publish raw measurements. No decisions.
        self.button_entity.publish(self.world.button_down("front"))
```

**2. Register the type** in `sim/devices/__init__.py`:

```python
DEVICE_TYPES = {..., "doorbell": VirtualDoorbellNode}
```

**3. Declare one in a house** — `sim/world/houses/default.yaml`:

```yaml
devices:
  doorbell_front:
    type: doorbell
    room: outdoor
```

**4. Write `sim/tests/test_doorbell_node.py`.** Every module gets unit tests; they are
part of the contract, not a follow-up.

### Things that will bite you

- **Object_ids are frozen.** Phase 2 diffs the compiled ESPHome entity list against
  `device.entity_manifest()`. A rename here is a rename in firmware and in every
  customer's hub, so choose the id once and treat it as an API.
- **No decisions.** Publish raw values. A lux threshold, a dwell timer or an occupancy
  state machine on a device is rule 2 broken, and the review will bounce it. The only
  permitted logic is the wall-switch reflex, the pump interlocks and the relay restore
  policy — see `docs/architecture.md`.
- **Out of domain means `UNAVAILABLE`.** Not the last value, not zero, and not a
  plausible-looking guess. Derived entities go unavailable *with* the raw reading they are
  derived from.
- **Safety is validated at construction.** `RelayChannel` refuses a latching relay or a
  restoring mode on a geyser, pump, motor or barrier, and raises `UnsafeChannelConfig`.
  Build the channel correctly; do not patch it afterwards, because the safety fields
  re-validate on assignment and will raise then too.
- **Respect the world's tick.** Set `tick_period` from `world.tick_s` unless the device
  genuinely needs to sample faster. A node ticking every second while the world integrates
  in 300 s steps re-reads identical physics 300 times and dominates the event queue.
- **Take `dt` seriously.** `on_tick(dt)` must be correct for any `dt`: long scenarios run
  with `tick: 60` or `tick: 300`, and an integrator that is only right at 1 s makes an
  eight-week run a work of fiction.

---

## 6. Running things

```bash
make sim                                  # every scenario; non-zero on FAIL or ERROR
python -m sim.runner --scenario tank_overflow_prevention -v
python -m sim.runner --list               # what is there
make sim-json                             # machine-readable results
make test                                 # unit suites: simulator and hub
make test-hub                             # hub only, four hub scenarios included
make coverage                             # both suites, with the coverage floors
make lint                                 # byte-compile + the wall-clock ban
VEYVIZ_REQUIRE_ALL=1 make sim             # PENDING counts as a failure (Phase 3)
```

`PENDING` means the scenario declared `requires: [hub]` and Phase 1 has no hub, so it is
written, validated and **not run**. Attaching a stub controller to make it pass would
create a second source of truth for hub policy, which is exactly what the Phase 1/Phase 3
split exists to prevent. Every pending scenario is listed loudly at the end of the run so
the debt stays visible.
