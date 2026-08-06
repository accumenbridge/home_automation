# Phase 1 — Review

**What this document is.** An honest accounting of what Phase 1 delivers, what every
scenario is currently saying, what was deliberately left out, and the questions Phase 2
has to answer before firmware is written. It is the document to read before deciding
Phase 1 is done.

**Status at the time of writing:** `make check` is green.

```
19 scenario(s): 15 PASS, 0 FAIL, 0 ERROR, 4 PENDING
398 unit tests passing, 89.6 % statement/branch coverage of sim/
243 assertions evaluated in 17 s of host time, spanning months of virtual time
```

---

## 1. What Phase 1 delivers

A complete, headless, deterministic model of a Kerala house, and the virtual ESP32-C3
nodes that live in it.

**The world** (`sim/world/`)

- **Weather** — a NOAA-style solar position (declination, hour angle, equation of time),
  a diurnal temperature sinusoid, anti-correlated humidity, cloud-scaled illuminance, and
  real sunrise/sunset. Phase 3's "astronomical sunset → sunrise" schedule will read
  something true rather than a table.
- **Thermal** — first-order room model integrated *analytically* over `dt`, so a 300 s
  step is as accurate as a 1 s step. Air temperature and relative humidity per room, with
  infiltration toward outdoor RH and compressor dehumidification. `heat_index` (Rothfusz,
  metric) is there for Phase 3 comfort.
- **Electrical** — grid with sag under load, an inverter with battery state of charge and
  a `MODIFIED_SINE` waveform, and loads with a real current profile: power factor, inrush
  multiple and window, temperature-dependent compressor duty, and a `health` term that
  makes a worn door seal run the compressor longer.
- **Water** — overhead tank and a separate sump, ultrasonic geometry (sensor offset, the
  distance the JSN-SR04T actually sees), inflow, household draw.
- **Occupancy** — people in rooms, rooms with typed partitions (`SOLID`, `THIN`, `OPEN`),
  and sensor physics that respect them: a PIR cannot see through any wall, a radar can
  bleed through a `THIN` one if its configured range reaches past it.
- **Houses** — `default` (three-bedroom Kerala home), `vacant` (Guardian: nobody home,
  monsoon), `guardian-hub_visitors` (visitors and caretakers), `society_gate`.

**The devices** (`sim/devices/`) — five node types, each publishing the entity set its
real firmware will: `switch4`, `db_module`, `presence`, `utility`, `gate`, plus the shared
BL0940 metering helper with anti-creep and modified-sine handling. The entity object_ids
are frozen, because Phase 2's acceptance test diffs the compiled ESPHome entity list
against `device.entity_manifest()`.

**The harness** (`sim/harness.py`, `sim/runner.py`) — YAML scenarios, 39 registered
actions, five assertion subjects, four observed metrics, everything validated before the
clock moves, and a failure report that prints the virtual timestamp, expected, observed,
the stated reason and the last fifteen world events.

**The rules, enforced** — `tools/check_no_wallclock.py` bans wall-clock reads, sleeps and
unseeded randomness from `sim/` at lint time; `RelayChannel.validate()` refuses an unsafe
relay configuration at construction time. See `docs/architecture.md`.

---

## 2. Scenario status

Fifteen scenarios prove things about the devices alone, with `NullController` attached —
which is a positive statement, not a limitation: with no controller in the house, nothing
else *could* have acted.

| Scenario | Status | What it establishes |
|---|---|---|
| `power_outage_and_restore` | **PASS** | A geyser stays off across an outage and a restore; the pooja lamp comes back because its channel carries a written reason; the DB module distinguishes mains from inverter. |
| `inverter_modified_sine` | **PASS** | On modified sine the BL0940s publish `UNAVAILABLE` for voltage and power, keep publishing current, and resume fully when mains returns. |
| `wifi_drop_60s` | **PASS** | Radio down for sixty seconds: the wall switch still drives the relay, and the client returns on aioesphomeapi's real backoff schedule, not the instant the AP is back. |
| `hub_offline_wall_switch_still_works` | **PASS** | No API client at all: the reflex still works and the node does not reboot itself (our `api_reboot_timeout: 0` matters, and this proves it). |
| `mmwave_neighbour_bleed_through` | **PASS** | A body in bed2 lights bed1's radar while bed1's PIR stays dark for twenty minutes — the contradiction that makes PIR confirmation mandatory before any turn-on. |
| `person_sits_still_20min` | **PASS** | PIR drops five seconds after motion stops; radar holds stationary presence for the full twenty minutes. |
| `walk_through_no_dwell` | **PASS** | A four-second transit raises and then clears both sensors, with no residual radar target for a dwell timer to trip over. |
| `geyser_dry_run_attempt` | **PASS** | With the sump dry the pump command is *accepted* and the contactor held open; when the sump refills the same held command fills the tank. The interlock refuses, not the switch. |
| `tank_overflow_prevention` | **PASS** | The contactor opens at 98 %, the command stays held, and the pump resumes when the household draws the level down. Then the transducer stops hearing an echo: distance, level, `tank_full` and `tank_empty` all go `UNAVAILABLE` together and the interlock *stops refusing*, because refusing on a level it no longer has would be the guess rule 3 forbids. |
| `ac_ir_command_lost` | **PASS** | A blocked IR command changes nothing and reports nothing — the silent failure the hub's power-feedback retry loop will exist to catch. |
| `fridge_seal_degradation_over_8_weeks` | **PASS** | Fifty-six days at `tick: 300` in 4.3 s: the *measured* duty cycle in the final week is >20 % above the measured first-week baseline. Nothing reads the parameter that caused it. |
| `triple_flip_hold` | **PASS** | Three flips inside the window raise the manual hold; one and two do not; the hold releases itself two hours later without touching the relay. |
| `vacant_house_humidity_spike` | **PASS** | A closed, unoccupied house under monsoon weather crosses 75 % RH *on its own* within hours and keeps climbing. The Guardian dry-cycle has a real precondition to respond to, not a scripted one. |
| `caretaker_nfc_visit` | **PASS** | A tap in, forty-five minutes in an empty house, a tap out: the visit is logged with its duration and corroborated by presence. |
| `daylight_no_lights` | **PASS** | At midday the living room is above 300 lx with every lamp off, an occupant is present, and no relay driving a light load changes state anywhere in the run. |

### The four PENDING scenarios

These are written in full — timeline, assertions and `because` text — and **not run**, but
they *are* built and preflighted: a pending scenario's world is constructed and every
entity, world path and metric it names is resolved before the run reports PENDING, so a
typo in a hub scenario is an ERROR today rather than a surprise on the day a controller is
first attached. `requires: [hub]` and Phase 1 has no hub. They are the target Phase 3 has to hit, and they
were written now, while the reasoning is fresh, rather than reconstructed later from a
memory of what we meant.

| Scenario | Why PENDING |
|---|---|
| `slab_crossing_warning` | Asserts the hub projects an April consumption of 283 units, crosses the 250-unit KSEB slab on day ten, warns **in rupees** while there is still time to act, and **changes nothing itself**. Tariff projection and notification are hub policy; there is no hub. |
| `guest_arrival_no_alert` | Asserts that a guest arriving at an occupied, unarmed house moves the body count 2 → 3 → 2 over ninety minutes and raises no alert. "Alert" is a hub concept, and the `alert:` assertion subject reads `Controller.alerts()`, which `NullController` leaves empty. |
| `night_wander_no_alert` | Asserts an armed house tolerates a resident getting up at 02:10 and walking four rooms: nothing entered, the count never moved, no alert. Arming state and the entry-vs-movement distinction are hub policy. |
| `window_entry_while_armed_alerts` | The positive case: an empty armed house, a window opens in bed2, the count goes 0 → 1, and the hub raises **exactly one** intruder notification, in the app, sounding nothing. Requires the hub's alert de-duplication. |

**They are not deferred quietly.** Every run lists them loudly at the end, and
`VEYVIZ_REQUIRE_ALL=1 make sim` promotes PENDING to a hard failure — which is the switch
Phase 3's CI turns on. That is the mechanism that stops "we will do it in Phase 3" from
becoming permanent.

Attaching a stub controller to make them green today was considered and rejected: it would
create a second source of truth for hub policy, which is exactly what the Phase 1/Phase 3
split exists to prevent.

### 2.1 Proof that the green ones can go red

Fifteen passing scenarios mean nothing on their own. A scenario that cannot fail still
prints `PASS`, and it costs more than an absent one because it retires the reviewer's
attention. `make mutation` breaks each safety rule on a throwaway copy of the tree and
fails if the scenario guarding it stays green:

| Rule broken | Guarding scenario | Result |
|---|---|---|
| Relay restore policy at boot | `power_outage_and_restore` | caught |
| Wall-switch reflex made to need the hub | `hub_offline_wall_switch_still_works` | caught |
| Dry-run interlock removed | `geyser_dry_run_attempt` | caught |
| Overflow interlock removed | `tank_overflow_prevention` | caught |
| Meter trusts a modified sine wave | `inverter_modified_sine` | caught |
| Radar bleed-through disabled | `mmwave_neighbour_bleed_through` | caught |

**This found a real defect on its first run**, and it is worth recording rather than
quietly fixing. `power_outage_and_restore` — the scenario guarding the flagship promise —
passed with the restore policy deleted.

The reason is instructive. For a fail-open contactor the coil drops out the moment the
supply goes, so the contact is already open before any firmware runs. `ALWAYS_OFF` at boot
is redundant on that path, and what actually protects the geyser is `RelayChannel.validate()`
refusing a latching relay for that load in the first place. The scenario was asserting an
outcome the physics produced on its own, and would have kept printing `PASS` while the
policy it claimed to test rotted away.

Where `restore_mode` is genuinely the only thing deciding is a **warm restart with the
supply up** — the OTA case. The coil never de-energises, none of the outage physics applies,
and without the policy a firmware update hands the customer a 3 kW element heating an empty
tank overnight. The scenario now runs that leg. It was never covered before.

A mutation whose pattern no longer matches the source reports `NOT-APPLIED` and fails the
run, so this check cannot silently stop testing anything.

---

## 3. What is deliberately not built

Each of these is a decision, not an oversight.

- **No automation of any kind.** No schedules, no lux thresholds, no occupancy state
  machine, no dwell timers, no comfort logic, no notifications. The devices publish raw
  measurements and accept commands. Every *when* is Phase 3's, on the hub, where it can be
  changed without reflashing a wall plate.
- **No hub, and no stub of one.** `sim/controller.py` defines the `Controller` protocol
  and a `NullController` that does nothing. The socket exists; nothing is plugged into it.
- **No firmware.** No ESPHome YAML, no `make lint-firmware`, no bench units. Phase 2.
  The entity manifests are frozen so that Phase 2 has a fixed target to be diffed against.
- **No cloud, no database, no app.** `docker-compose.yml` carries commented service blocks
  for hub, cloud, postgres and edge-vision with their volumes, ports and dependency edges,
  so those phases slot in rather than force a rewrite.
- **No gate scenario.** `VirtualGateNode` and the `society_gate` house are built and unit
  tested — barrier travel timing, the photocell abort-and-reopen, tag publication without
  an authorisation decision — but no end-to-end scenario exercises them. The gate product
  is a Phase 3+ line item and the authorisation policy that would make a scenario
  meaningful lives on the hub. **This is the largest gap in Phase 1's coverage and should
  be closed before the gate product is quoted.**
- **No energy tariff arithmetic.** `docs/kseb-tariff.md` has the slab structure; nothing
  computes rupees yet. `slab_crossing_warning` is where it will be proved.
- **No network model below the API.** WiFi is up or down, with a real reconnect backoff.
  There is no packet loss, no latency distribution and no mDNS. Phase 2 with real hardware
  is a better place to learn what those actually look like than a model invented here.
- **No multi-house or fleet concerns.** One house per run.

---

## 4. Open questions Phase 2 must answer

Phase 2 is firmware. These are the questions that cannot be answered from a simulator, in
the order that blocks the most work.

**1. Does the compiled entity list match `device.entity_manifest()` exactly?**
The whole Phase 1/Phase 2 seam rests on this. Object_ids are frozen here, but ESPHome
derives its own object_id from the entity name, and `sim/esphome_api.py` ships
`esphome_object_id()` modelling that derivation *without enforcing it yet*. Phase 2 must
run the diff, and then either the firmware names or the simulator ids move — once, in one
commit, before any customer's hub has an entity id in it.

**2. What are the real BL0940 calibration constants, and what is the anti-creep floor?**
`ANTI_CREEP_W = 1.0` and `ANTI_CREEP_A = 0.02` are design values. A bench unit with a
known resistive load, a known LED load and a known compressor decides them. Every energy
figure the customer ever sees depends on this measurement.

**3. Does the real BL0940 actually go unavailable on modified sine, or does it lie?**
The simulator publishes `UNAVAILABLE` for voltage and power under `MODIFIED_SINE` because
that part cannot produce a trustworthy RMS figure off that waveform. It must be confirmed
that the *real* part does not instead report a confident, wrong number. If it does, the
firmware has to detect the waveform and suppress the reading itself — and that is a
firmware change, not a hub one.

**4. What is the true JSN-SR04T behaviour outside 20–400 cm, and in a real tank?**
The simulator publishes `UNAVAILABLE` outside the datasheet range. Real ultrasonic in a
tank has multipath off the walls, foam and condensation on the transducer. How many samples
does the median filter actually need, and does the sensor return a wrong-but-plausible
distance rather than nothing?

**5. What is the real wall-switch debounce, and does the triple-flip window survive it?**
`triple_flip_hold` assumes a detection window and a debounce that the simulator chose.
Real switches — and Kerala's installed base is a mix of decades of them — bounce
differently. Measure several, then set the window so the gesture is reliable for a person
and not triggered by a bouncing contact.

**6. Do the ESP32-C3 nodes really survive on the circuits they switch?**
The harness models nodes losing power with the house. Confirm the SMPS hold-up time, and
decide whether a supercap or a small buffer is needed for a clean shutdown — and whether
any state must be persisted across it.

**7. Does `api_reboot_timeout: 0` behave as expected on real firmware?**
`hub_offline_wall_switch_still_works` asserts a node with no API client does not reboot
itself. Stock ESPHome reboots after fifteen minutes; our config line turns that off. Verify
it on hardware, because if it does not hold, every node in the house reboots on a loop
during a hub outage — the exact moment they must be most stable.

**8. What does the IR blaster's real range and reliability look like?**
`ac_ir_command_lost` models a blocked line of sight as a total, silent failure. Real IR is
partial: it works at three metres and not at five, and it works until somebody moves a
chair. Measure the envelope, because the hub's power-feedback retry loop has to be tuned to
it.

**9. Relay lifetime, and which channels should be monitored for wear.**
Bistable relays are rated in cycles. A fan channel on a hub schedule may see far more cycles
per day than a human would produce. Phase 2 should decide whether cycle counting belongs on
the device (it is measurement, so it is permitted) and what the replacement threshold is.

---

## 5. How to verify these claims yourself

```bash
make install
make check                    # lint, unit tests, every scenario
make coverage                 # the coverage floor
VEYVIZ_REQUIRE_ALL=1 make sim # what Phase 3's CI will run; four PENDING become failures
python -m sim.runner --scenario vacant_house_humidity_spike -v
```
