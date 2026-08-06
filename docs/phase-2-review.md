# Veyviz Phase 2 review — firmware

**What this document is.** An account of what the Phase 2 firmware actually does,
written after it was built, against the files that exist. It is not the plan. Where
the plan and the result differ, the result is recorded and the difference is named.

**Scope.** Everything in `firmware/packages/` and `firmware/devices/`, validated with
ESPHome **2026.6.5** (`.venv-esphome/bin/esphome`). Nothing here has run on hardware —
see §6 for the list of claims that a bench unit, and only a bench unit, can settle.

**Date of record:** 2026-08-06. Firmware version `0.1.0`.

---

## 1. What Phase 2 delivers

Five device types, seven device files, one shared base package, all validating.

| Package | Devices | What it is |
|---|---|---|
| `base.yaml` | every node | API (`reboot_timeout: 0s`), OTA, safe mode, WiFi + AP fallback, captive portal, `improv_serial`, status LED on GPIO8 **active HIGH**, logger on **USB CDC**, and the seven entities every node carries. |
| `metering.yaml` | switch modules, DB module | One BL0940 on its own UART, `legacy_mode: false`, anti-creep filters. Parameterised: included once by `switch4.yaml`, twice (with `vars:`) by `db_module.yaml`. |
| `switch4.yaml` | `sw-living`, `sw-bed1` | Four latching relay channels through a 74HC595, four wall switches through a 74HC165, four manual holds, one BL0940. |
| `db_module.yaml` | `db-main` | Four fail-open contactor channels, **two** includes of `metering.yaml` on two UARTs, and the grid-side sense that sits before the inverter changeover. |
| `presence.yaml` | `presence-living`, `presence-bed1` | LD2410 mmWave, PIR, BH1750 lux, SHT3x temp/RH, IR transmit + receive. |
| `tank_pump.yaml` | `utility-pump` | Ultrasonic tank level, pump contactor, dry-run and overflow interlocks. |
| `gate.yaml` | `gate-main` | RC522 RFID on SPI, boom-barrier dry contacts, safety photocell, inductive loop, limit switches. |

**Validation — every device, no exceptions:**

```
$ cd firmware/devices && ../../.venv-esphome/bin/esphome config <device>.yaml
db-main          INFO Configuration is valid!
gate-main        INFO Configuration is valid!
presence-bed1    INFO Configuration is valid!
presence-living  INFO Configuration is valid!
sw-bed1          INFO Configuration is valid!
sw-living        INFO Configuration is valid!
utility-pump     INFO Configuration is valid!
```

Each run also emits `WARNING GPIO8 is a strapping PIN and should only be used for I/O
with care.` That warning is expected and accepted: GPIO8 is the status LED, driven
**active HIGH** precisely so the strap is not held low through reset. It is the one
warning in the build and it is the correct trade.

The Phase 1 simulator suite is unaffected: **405 passed** (`python3 -m pytest
sim/tests -q`, 49.6 s).

---

## 2. Per-device entity counts and pin usage

Counts are from `tools/entity_diff.py`, which reads the validated config. Every node
carries the same **7 base entities**: `status`, `uptime`, `wifi_signal`,
`veyviz_version`, `device_type`, `restart`, `factory_reset`.

### switch4 — `sw-living`, `sw-bed1`

**23 entities.** Base 7 + `relay1..4` + `hold1..4` + `wall1..4` + `meter_voltage /
current / power / energy`.

**Pins: 6 of the 8 free GPIOs, plus both UART0 pins. GPIO0 and GPIO1 spare.**

| GPIO | Use |
|---|---|
| 3 / 4 / 5 | 74HC595 data / clock / latch → 8 relay coil lines |
| 6 / 7 / 10 | 74HC165 data / clock / load → 4 wall switches (+4 unused inputs) |
| 20 / 21 | BL0940 RX / TX (**4.7 kΩ pull-up on GPIO20**) |
| 0, 1 | spare |

The BL0940 landing on GPIO20/21 is inherited from `metering.yaml`'s defaults, which
`switch4.yaml` does not override. It is correct — UART0 is free on every node — but it
is **not** where the old pin map put it, and the pull-up moves with it.

### db_module — `db-main`

**21 entities.** Base 7 + `relay1..4` + `meter_a_*` ×4 + `meter_b_*` ×4 +
`grid_voltage` + `grid_frequency`. `grid_adc` is internal and is not one of them.

**Pins: all 8 free GPIOs, plus both UART0 pins. Nothing spare.**

| GPIO | Use |
|---|---|
| 0 | grid zero-cross opto → `pulse_meter` |
| 1 | grid voltage divider → ADC1 → `ct_clamp` |
| 3 / 4 / 5 / 6 | contactor pilot drives K1–K4 |
| 7 / 10 | BL0940-A TX / RX |
| 21 / 20 | BL0940-B TX / RX |

`grid_adc` is the raw ADC feeding `ct_clamp`; it carries no `name:` and never crosses
the API, so it is not in the count above. It used to be, through a limitation in the
acceptance test that is now closed — see §5 item 1.

### presence — `presence-living`, `presence-bed1`

**20 entities.** Base 7 + `mmwave_presence` / `mmwave_moving` / `mmwave_still` +
`pir` + `mmwave_moving_distance` / `mmwave_still_distance` /
`mmwave_detection_distance` / `mmwave_moving_energy` / `mmwave_still_energy` +
`illuminance` + `temperature` + `humidity` + `ir_last_received`. Plus one API action,
`send_ir_coolix`, which is not an entity.

**Pins: 6 of 8. GPIO0 spare (reserved for a Guardian reed switch).**

| GPIO | Use |
|---|---|
| 4 / 5 | LD2410 UART1 RX / TX at 256000 baud |
| 6 / 7 | I²C SDA / SCL at 100 kHz — BH1750 (0x23), SHT3x (0x44) |
| 10 | PIR |
| 3 | IR transmit |
| 1 | IR receive (TSOP38238, inverted) |

### utility — `utility-pump`

**16 entities.** Base 7 + `tank_distance`, `tank_level`, `pump_runtime_today`,
`pump_running`, `sump_float`, `tank_full`, `tank_empty`, `pump`, `pump_lockout`.

**Pins: 5 of 8. GPIO0, GPIO1, GPIO10 spare.**

| GPIO | Use |
|---|---|
| 3 / 4 | ultrasonic trigger / echo (echo divided to 3.3 V) |
| 5 | pump contactor pilot drive |
| 6 | contactor auxiliary contact → `pump_running` |
| 7 | sump float → dry-run interlock |

`sump_float` is not in the Phase 2 contract's entity list and is published anyway,
deliberately: it is raw measurement, and without it the hub can only learn there is no
source water by commanding the pump and reading `dry_run` back — it cannot decide
*not* to ask.

### gate — `gate-main`

**14 entities on the API.** Base 7 + `barrier_open`, `barrier_close`,
`loop_detector`, `photocell`, `last_tag`, `barrier_state`, `tag_reads_today`. The two
limit switches exist on the chip and are internal, so they are not among them.

**Pins: all 8 free GPIOs, plus both UART0 pins. Nothing spare.**

| GPIO | Use |
|---|---|
| 21 / 20 / 1 | SPI CLK / MOSI / MISO (RC522) |
| 7 | RC522 CS — **10 kΩ pull-up mandatory**, GPIO21 is also ROM UART0 TX |
| 3 / 4 | barrier OPEN / CLOSE dry contacts, 500 ms pulses |
| 5 / 6 | loop detector / photocell (NC contact) |
| 0 / 10 | limit fully-open / fully-closed (internal) |

The reader is `rc522_spi`, not `pn532_spi` and not Wiegand: natively 3V3 so nothing on
the bus needs shifting, no mode jumper to be left wrong inside a sealed pillar, and
`on_tag` yields a plain UID string instead of pulling in the NDEF stack. The four SPI
pins are why this node spends GPIO20/21.

---

## 3. Verified behaviour

Each item here was checked against the installed ESPHome source or the validated
config, not against documentation or recall. Anything that could only be settled on
hardware is in §6 instead.

**Relay and restore semantics**

* `TemplateSwitch::setup()` calls `turn_on()`/`turn_off()` on the restored state and
  `write_state()` fires `turn_on_action`/`turn_off_action`. The **boot re-pulse**
  therefore works, and putting the coil pulse in a separate `on_turn_on:` trigger
  would fail silently — that trigger does not fire on restore. All four switch4
  channels put the pulse in the action.
* **Write-ahead is in place on every actuator**: `switch.template.publish` precedes
  the coil pulse in all eight switch4 actions, precedes the interlock evaluation in
  `pump`, and precedes the relay pulse in both barrier switches.
* `restore_mode: ALWAYS_OFF` on `pump` means `TemplateSwitch::setup()` calls
  `turn_off()`, which fires `turn_off_action`, which publishes `pump=false` and runs
  the interlocks — so the contactor is driven low at boot with no `on_boot:` block.
* The DB module's four channels are `switch: platform: gpio` with
  `restore_mode: ALWAYS_OFF`. There is nothing to write ahead of and nothing to
  re-pulse; fail-open is true in copper before it is true in YAML.

**Shift registers**

* `SN74HC165Component::loop()` calls `read_gpio_()` every iteration. There is no poll
  interval to configure, so the wall-switch reflex keeps sub-frame latency by
  construction.
* `sn74hc595` with `type: gpio` requires `data_pin`, `clock_pin`, `latch_pin`;
  `oe_pin` is **optional and `switch4.yaml` does not declare it**. Consequences in §5.
* The 595 and 165 each own their clock pin — they cannot share one, contrary to the
  original pin map.

**BL0940**

* `legacy_mode` defaults to **true** in the component schema
  (`cv.Optional(CONF_LEGACY_MODE, default=True)`), and with it true the component
  **rejects** `resistor_shunt` / `resistor_one` / `resistor_two` outright. Every
  Veyviz metering block sets it false. Derived from the DB module's values:
  `Uref ≈ 17158.9`, `Iref ≈ 1330065.7`, `Pref ≈ 3565.5`, `Eref ≈ 30603.1`, against
  legacy's fixed 33000 / 275000 / 1430 / 12121 — a **1.92×** error on voltage and
  power if the default were left in place.
* Anti-creep is not a device option: the chip's fast-RMS threshold is hard-coded in
  the component's init table. It is implemented as `filters:` lambdas, which run
  before publish, so the creep value never reaches the API.

**LD2410**

* The shipped part is the LD2410 and the firmware is written against its real sensor
  names. `mmwave_distance` and `mmwave_target_count` — both in the original plan — do
  not exist on it: the LD2410 reports three distances and no target count.
* The platform applies `settle: 1000ms` to every binary sensor by default. Veyviz
  overrides all three to `filters: []`, because `settle` is a dwell timer and dwell is
  the hub's. The sensor-side defaults (`timeout: 1000ms` +
  `throttle_with_priority: 1000ms`) are left alone — distance and energy are telemetry
  and unthrottled they would push ~10 updates/s/sensor at the API for no gain.

**Grid sense**

* `grid_frequency` uses `pulse_meter` with `timeout: 60ms` and a filter that maps the
  timeout marker to `NAN`, so it goes **unavailable** with no mains rather than
  publishing 0.0 Hz. `pulse_counter` was rejected: it divides a count by a fixed
  window, so a mains failure would decay over that window instead of appearing at the
  first missing edge.
* `grid_voltage` uses the stock `ct_clamp` component over a raw `adc` with
  `update_interval: never`, which returns `sqrt(mean(x²) − mean(x)²)` over a 400 ms
  window — true RMS with the 1.65 V bias removed. It publishes **0.0 V** during an
  outage, not unavailable: zero volts on the mains side is a true reading, and
  unavailable would claim the sensor failed.

**Ultrasonic**

* `ultrasonic` was chosen over `jsn_sr04t` after reading `jsn_sr04t.cpp`: on a bad
  checksum, no reply, or any reading under 250 mm it logs a warning and **publishes
  nothing**, so the entity holds its last good value forever and a transducer that has
  fallen out of the tank lid reads as a plausible water level. `ultrasonic` publishes
  NAN on both timeouts.
* `tank_level`, `tank_full` and `tank_empty` are published from `tank_distance`'s
  `on_value` and go unavailable with it. A threshold cannot be more certain than the
  number it is applied to. Binary sensors have no NaN, so the firmware calls
  `invalidate_state()`, which the API reports as missing state.

**Acceptance test**

```
$ python3 tools/entity_diff.py
  MATCH   db-main             21 entities == sim/db_module
  MATCH   gate-main           14 entities == sim/gate
  MATCH   presence-bed1       20 entities == sim/presence
  MATCH   presence-living     20 entities == sim/presence
  MATCH   sw-bed1             23 entities == sim/switch4
  MATCH   sw-living           23 entities == sim/switch4
  MATCH   utility-pump        16 entities == sim/utility

All 7 device type(s) expose an identical entity set.
```

All seven devices match the simulator exactly. Two of them did not at the time this
review was first written; the cause was the tooling limitation in §5 item 1, not a
firmware defect, and it is now closed.

---

## 4. Deliberately deferred

Named here so nobody re-discovers them as gaps.

* **All hub-side decision logic.** No thresholds, no dwell timers, no occupancy state
  machine, no tag whitelist, no pump schedule, no tariff arithmetic. The devices
  publish raw measurement. The three exceptions are the ones the contract allows and
  no more: the wall-switch reflex, the pump dry-run/overflow interlocks, and the gate
  photocell abort — each on-device because it must survive the hub being dead, and
  each a *refusal* rather than a policy.
* **LD2450 support.** Documented as a future package (`presence_ld2450.yaml`), not a
  runtime option. Supporting both radars in one package would mean half the entities
  being absent on half the installs.
* **Per-room entity naming.** Every switch module ships `Relay1..Relay4`. ESPHome has
  no `object_id:` key, so renaming a channel moves the entity and breaks every hub rule
  written against it. Friendly naming is hub-side, where it is an edit and not a
  reflash.
* **`SENSE_ACTUAL` and relay feedback contacts.** Retired, not postponed. See §5.
* **Per-batch calibration constants.** `calibration.md` §1.6 defines the process; no
  constants exist yet because no boards exist yet.
* **A firmware-side load-kind check.** The simulator's `RelayChannel.validate()` /
  `UnsafeChannelConfig` refusal has no counterpart on the chip, and cannot have one —
  the ESP32 has no idea what is wired to a channel. Enforcement is the install survey
  and the bench checklist (`wiring-and-pinmap.md` §3.2, §10.10).
* **Reading the compiled entity stream.** `entity_diff.py` parses validated YAML, not
  a live `ListEntities`. It therefore cannot see platform-applied defaults and cannot
  distinguish internal entities. `esphome-fidelity.md` §E recommends compiling for the
  `host` platform and reading the real stream with `aioesphomeapi`; that remains
  unbuilt.

---

## 5. Divergences and open items

Items 1 and 2 are for whoever owns the simulator and the tooling; items 3 and 4 are
firmware changes in files this review did not own; item 5 is a retirement notice.

1. ~~**`entity_diff.py` reports internal entities.**~~ **CLOSED at the integration
   pass.** ESPHome stamps a `name:` onto an entity from its `id` when none is given —
   and, alongside it, `internal: true`. `grid_adc` (db-main) and `limit_open` /
   `limit_closed` (gate-main) therefore appeared in the firmware side of the diff even
   though they never cross the API. They were **not** added to the simulator, which
   would have modelled entities the real device does not put on the wire; the tool now
   skips what ESPHome marks internal, which is the same question the simulator's
   manifest answers. All seven devices match.

2. **`sim/` reconciliation for presence is done; the LD2410 rename landed.** All four
   presence and switch devices now match. Recorded here only so the next reader does
   not go looking for an outstanding rename.

3. ~~**`metering.yaml` has its divider legs swapped.**~~ **CLOSED at the integration
   pass.** It shipped `divider_r1: "1950.0"` / `divider_r2: "1.0"`; the component's R1
   is the **small** leg (datasheet 0.51 kΩ) and R2 the large one (1950 kΩ), so the
   derived `Uref` was ≈ 65,591,158 instead of ≈ 17,159 and a switch module would have
   published `meter_voltage` and `meter_power` roughly **3800× low**. Fixed in place,
   and fixed once: the same pass collapsed the DB module's two hand-copied BL0940
   blocks onto `metering.yaml`, which is now included with `vars:` (one include per
   meter). `esphome config sw-living.yaml` and `db-main.yaml` both now derive
   `voltage_reference: 17158.92`. `calibration.md` §1.0 records the closure.

4. **`switch4.yaml` does not declare the 595's `oe_pin`.** Reading `sn74hc595.cpp`:
   the component drives OE̅ high before the first write and low after the zero word is
   latched **only when `oe_pin` is configured**. Without it, OE̅ must be strapped low
   on the board, and a 74HC595's storage register is undefined at power-on — so a coil
   line can be driven high before `setup()` runs, and on a *latching* relay a spurious
   pulse is a contact that stays moved. The recommended fix is one line:
   `oe_pin: GPIO0` (GPIO0 and GPIO1 are spare on this device type), plus a 10 kΩ
   pull-up to 3V3 on the board. Until then the ULN2803 input pull-downs are the only
   defence and they lose to an actively-driven output. Bench check
   `wiring-and-pinmap.md` §10.7 — *no relay clicks in the first second* — is what
   catches it.

5. **The latching-relay feedback contact is retired.** `esphome-fidelity.md`
   "Wiring implications" concluded that each latching channel needs an auxiliary
   contact wired back to a GPIO, at +1 GPIO and +1 isolation path per channel, and the
   old pin map allocated 165 inputs 4–7 to them. **Superseded.** A latching relay only
   moves when its coil is pulsed and only this chip pulses it, so flash *is* the
   contact position; write-ahead plus boot re-pulse closes the single remaining gap,
   and the re-pulse *corrects* a divergence where sensing would only report one.
   `wiring-and-pinmap.md` §3.3 carries the full argument and the instruction not to
   wire aux contacts. That fidelity section should be marked superseded rather than
   deleted, since boards may exist that were built to it.

6. **Pin-map corrections now documented.** The switch module's BL0940 is on GPIO20/21
   (not GPIO7/GPIO10); the 595 and 165 do not share a clock; the utility node has one
   float input (sump) and no tank-high-float GPIO, the mechanical high float staying in
   series with the contactor coil; the gate node is SPI RFID, not Wiegand; and all four
   switch-module channels are latching, so the old "channel 4 is the fail-open one"
   rule is gone and **no** switch-module channel may carry a geyser, pump, motor, AC or
   uncontrolled socket.

---

## 6. What needs a bench unit, not code

Every item below is a number this firmware assumes and cannot check. They are stated
with their expected value so the bench has something to confirm or replace, rather
than being omitted until hardware arrives.

| Claim | Expected | How the bench settles it |
|---|---|---|
| **74HC595 power-on coil safety** (§5 item 4) | No relay click in the first second, all loads disconnected | Power a populated board with a scope on two coil lines. This is the highest-priority bench item on the list: it is the one that could move a contact nobody asked to move. |
| Latching relay pulse width | **30 ms** (`relay_pulse`); datasheet minimum + margin | Reduce until the relay misses, then take the reliable value + 50 %. Trim the substitution if the part is faster. |
| Two coils pulsed in one loop iteration | 5 V rail holds; no brownout | Pulse two channels together with WiFi TX active, scope the 3V3 and 5 V rails. Decides HLK-PM01 (3 W) vs HLK-PM03 (5 W). |
| Wall-switch to contact latency | ≈ **75 ms** (one loop iteration + 40 ms debounce + 30 ms pulse); spec ≤ 100 ms | Scope the wall-switch contact against the relay coil. The loop period is whatever the firmware achieves, not something we specify — measure it. |
| `ct_clamp` achieved sample rate on GPIO1 | The design assumes ~4 kHz over a 400 ms window; the real figure is whatever `loop()` manages | `ct_clamp` logs it at boot. Read the log. If it is far below 4 kHz the 20-cycle window is still fine but the RMS noise floor changes, and `grid_voltage_deadband` (20 V) may need revisiting. |
| `grid_voltage` accuracy | **±2 V** after calibration | `calibration.md` §1.9 against a reference analyser. |
| Mains-loss detection latency | ≤ **200 ms** to `grid_voltage = 0.0`; the 60 ms `pulse_meter` timeout should show on `grid_frequency` first | Open the grid-side supply with both entities logged at full rate. |
| One opto pulse per mains cycle | **50 pulses/s at 50 Hz**, giving `pulses/min ÷ 60 = Hz` | Scope the opto output. A board fitted with back-to-back optos needs `grid_zc_pulses_per_cycle: 2.0` and nothing else changes. |
| BL0940 CT burden equivalent | **5 mΩ** (100 A : 50 mA into a 10 Ω burden) | Measure the fitted burden and re-derive `meter_shunt_mohm`. The whole §1.0 calibration chain hangs off this number. |
| BL0940 open-drain TX pull-up | 4.7 kΩ within 10 mm; line idles high | Scope it. Intermittent `unavailable` metering is this resistor until proven otherwise. |
| Switch module current sense: shunt vs internal CT | Undecided | First bench unit. A shunt is smaller; a CT keeps the sense side off the mains reference. |
| DB enclosure width | 4M budgeted, may become 6M with the second BL0940 and the antenna gland | Build one and measure. |
| Switch module dimensions and depth | 47 × 46 × 20 mm, needs ≥ 25 mm clear depth | Fit one into a real 3M and a real 4M box with existing wiring pushed back. |
| GPIO11 bonding on the MINI-1 | Assumed **not** bonded out; treated as unusable regardless | Read the module datasheet. Until then the blacklist stands on the chip-level fact that GPIO11's pad is VDD_SPI. |
| LD2410 gate thresholds and margins | Margin **+15**, floors **20/25**, absence delay 30 s (living) / 120 s (bedroom) | `calibration.md` §2, against the first ten real rooms — revised centrally, not per site. |
| Enclosure thermal rise | ≤ **15 °C** above ambient at 2 kW, 10 min | BL0940 internal-temperature register, lid on. |
| IR transmit reach | Not specified | Non-blocking transmit is set so a ~100 ms Coolix frame cannot stall the LD2410's 10 Hz UART stream and overrun its RX buffer. Confirm both halves: the AC responds, and the radar does not drop frames during a send. |
