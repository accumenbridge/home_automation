# Veyviz — Calibration and Commissioning Measurements

**Audience:** the bench technician who calibrates metering boards before they ship,
and the commissioning engineer who tunes presence nodes in the customer's house.

Everything here ends in a **number you check against**, not a judgement. If a step
does not end in a pass/fail number, it is not finished. Numbers marked **(TCB)** are
*to confirm on first bench unit* — they are the value we expect and design against,
and the bench either confirms them or replaces them.

Two rules that override everything below:

1. **Never calibrate on an inverter supply.** A modified-sine waveform makes the
   BL0940's RMS voltage and active power untrustworthy by construction; firmware
   publishes `unavailable` for them. A "calibration" done on one is a fiction.
   Bench supply must be grid mains or a pure-sine source, verified once per shift.
2. **Silence beats a wrong number.** If a reading cannot be made trustworthy, the
   correct outcome is `unavailable`, not a fudged constant. Do not calibrate a fault
   out of existence.

---

## 1. BL0940 energy metering calibration

### 1.0 Before you calibrate anything: `legacy_mode` and the schematic constants

**Read this section even if you never touch a YAML file.** It is the difference
between a bench pass that means something and one that certifies a factor-of-two
error, and it is the first thing to check when a board's readings are wrong by a
suspiciously round ratio.

**What the option does.** ESPHome's `bl0940` component has two entirely separate ways
of turning the chip's raw registers into volts, amps and watts.

* **`legacy_mode: true` — and this is ESPHome's DEFAULT.** The component ignores your
  board completely and applies four hard-coded constants carried over from the
  original implementation's reference design: `UREF = 33000`, `IREF = 275000`,
  `PREF = 1430`, `EREF = 3.6e6 / 297`. It also uses the legacy read/write commands
  (`0x50` / `0xA0`). It will not accept `resistor_shunt`, `resistor_one` or
  `resistor_two` at all — the component raises
  *"Option 'resistor_shunt' is only allowed when legacy_mode: false"* — so a config
  that leaves the default in place is not merely uncalibrated, it is silently
  calibrated **to somebody else's shunt**.
* **`legacy_mode: false`** — the component derives the same four constants from the
  divider and shunt values you give it, using the BL0940 application note's formulae:

  ```
  Uref = 79931 / Vref * (R1 * 1000) / (R1 + R2)
  Iref = 324004 * Rshunt / Vref
  Pref = Uref * Iref * 4046 / 324004 / 79931
  Eref = Pref * 3600000 / (1638.4 * 256)
  ```

  `Vref` defaults to **1.218 V**, the chip's internal reference; leave it alone unless
  a bench measurement says otherwise.

**Every Veyviz metering block sets `legacy_mode: false`.** There is now exactly one
such block in the tree: `firmware/packages/metering.yaml`. The switch module includes
it once and the DB module includes it twice with `vars:` (one instance per meter), so
`legacy_mode` and the anti-creep filters cannot be right on one device and wrong on
another. The comment above it says why: every figure this product shows a customer is in **rupees**, computed
from these registers, so shipping the reference design's constants would put a
systematic error straight onto a bill projection.

**The size of that error, on this board's numbers.** Legacy `UREF = 33000` against the
DB module's derived `Uref ≈ 17159` is a factor of **1.92** — a customer's 230 V would
publish as ~120 V and, with power scaled the same way, a 3 kW geyser would bill at
about half its real consumption. That is not a rounding difference the bench would
catch as "slightly low". It is the sort of error that looks plausible on a dashboard
for a year.

**The three substitutions you actually set.** One name each, the same on every device
type — the two packages used to spell them differently, which was a trap of its own:

| | substitution | Units | Meaning |
|---|---|---|---|
| Shunt / burden | `meter_shunt_mohm` | **mΩ** | `resistor_shunt`. On a shunt board it is the shunt. On a CT board it is the CT's **equivalent** shunt: a 100 A : 50 mA unburdened clamp into a 10 Ω board burden gives 0.5 V at 100 A, i.e. **5 mΩ equivalent**. The DB module sets 5.0; the package default is the datasheet's 1 mΩ RL, because whether the switch module carries a shunt or a CT is still a bench decision. **(TCB: confirm the burden value on the first bench unit and re-derive.)** |
| Divider low leg | `divider_r1_kohm` | **kΩ** | `resistor_one` — **R1 is the SMALL one**, the bottom leg the chip's V pin sits across. Datasheet reference: **0.51 kΩ**. |
| Divider high leg | `divider_r2_kohm` | **kΩ** | `resistor_two` — the series string to live. Datasheet reference: **1950 kΩ** (5 × 390 kΩ). |

Set them on the **device** file to calibrate one install, or on `db_module.yaml` /
`metering.yaml` to change the batch default. The DB module passes them through into
both of its meter includes, so a device-file override reaches meter A and meter B
together.

**R1 and R2 are not interchangeable and swapping them is not a small error.** With
R1 = 0.51 / R2 = 1950 the derived `Uref ≈ 17159`. Swap them and it becomes
**≈ 65,591,158** — voltage publishes about **3800× low**, i.e. a fraction of a volt
where 230 V should be. If a board reads essentially zero volts while current and the
UART are both healthy, check the ordering of these two substitutions before you
suspect the divider.

> **Closed at the Phase 2 integration pass.** `firmware/packages/metering.yaml` used to
> ship `divider_r1: "1950.0"` and `divider_r2: "1.0"` — the two legs the wrong way
> round — so any switch module flashed with it would have published `meter_voltage` and
> `meter_power` at roughly 1/3800 of the true figure. It now ships the datasheet
> ordering (0.51 / 1950) and derives `Uref ≈ 17159`, the same figure the DB module
> derives. If you meet a board flashed before that fix, **do not calibrate around it**:
> no `calibrate_linear` gain of 3800 is acceptable — reflash and start §1.2 again.
> Verify with `esphome config <device>.yaml | grep voltage_reference`; anything in the
> millions means the legs are swapped again.

**Order of operations, and it matters.** The schematic constants come **first** and the
bench fit comes **second**:

1. Set `legacy_mode: false` and the three substitutions from the **schematic** — the
   resistors and burden actually fitted, not measured values. This gets the reading to
   within the component tolerance of correct, typically a few percent.
2. Then run §1.2–§1.4 and express what is left as `calibrate_linear` filters.

Doing it the other way round — leaving `legacy_mode` at its default and absorbing the
1.92× into a `calibrate_linear` gain — produces numbers that pass §1.5 on the bench
and then move when anything about the board changes, because the constant is
compensating for a design mismatch rather than a component tolerance. A
`calibrate_linear` gain outside roughly **0.9–1.1** is a signal that something upstream
is wrong; investigate it, do not adopt it.

**Recorded per unit.** The three substitution values in force go into the calibration
record (§1.7, `bl0940` block) alongside the constants. A record without them cannot be
reproduced, because the same raw readings mean different things under different
divider values.

### 1.1 What you need

| Item | Specification | Why this and not something cheaper |
|---|---|---|
| **Reference power analyser** | Class 0.2 or better, true-RMS, single-phase, with a **calibration certificate in date**. Yokogawa WT310E or equivalent. | The device under test is being accepted to ±1 %. A reference must be at least 4× better than the acceptance limit or you are measuring the reference. |
| Load bank | Resistive, switchable, PF ≥ 0.99: incandescent lamps or a heater bank. Steps at ~200 W, ~2000 W, ~3000 W. | A resistive load at PF 1 separates gain error from phase error. Calibrating on a motor or an SMPS load mixes the two and you cannot tell which you fixed. |
| Variac or a stable feed | Mains within ±3 % over the session | A wandering supply looks exactly like a drifting gain. |
| True-RMS clamp meter | Class 2, 0.1 A resolution | **Field** verification only. Never used to set a constant. |
| Reference CT | One CT per batch, individually characterised against the analyser | See §1.6 — the CT is the dominant error term, not the board. |
| Thermometer | ±1 °C | Ambient goes on the record; the BL0940's own internal-temperature register goes on it too. |

### 1.2 Before the first measurement

1. Board fully assembled and in its enclosure, lid on. Calibrating a bare board and
   then boxing it changes the thermal environment and the divider's temperature.
2. **Warm-up: 10 minutes powered with the load bank at 2 kW.** The BL0940's gain
   drifts during the first few minutes. Log the internal-temperature register at the
   start and end; a delta above 15 °C means the enclosure has a ventilation problem
   and the unit is a **fail**, not a calibration candidate.
3. Confirm the pull-up: `meter_voltage` must be publishing a number, not
   `unavailable`. Intermittent `unavailable` at this stage is almost always the
   **missing or badly placed 4.7 kΩ pull-up on the BL0940 TX / MCU RX line**
   (`wiring-and-pinmap.md` §1.3). Fix the board; do not proceed.
4. Firmware in **calibration mode**: all `calibrate_linear` filters removed or set to
   identity, so you are reading raw values. Record the firmware version on the sheet.
   **Confirm at the same time that the config has `legacy_mode: false` and the three
   schematic substitutions of §1.0**, and copy those three numbers onto the sheet
   before the first reading. Calibrating a board still running ESPHome's default
   constants produces a gain near 1.92 and a record that certifies nothing. The
   anti-creep filters (§1.5) stay in — they are product behaviour, not calibration.
5. CT (if fitted) clipped fully closed around the single live conductor of the load
   bank, arrow toward the load. A CT that has not clicked shut reads 10–40 % low and
   reads *stably* low, which is indistinguishable from a gain error until you open the
   clamp and look.

### 1.3 Measurement points

Take each point as the **mean of 30 consecutive published samples** after the reading
has settled for 30 s. Single readings are not data.

| Point | Load | What is recorded |
|---|---|---|
| **P0** | 0 W (load bank off, board energised) | DUT `current`, `power`; reference V |
| **P0b** | ~5 W (one LED lamp) | DUT `current`, `power` — proves anti-creep is not masking a real load |
| **P1** | ~200 W | Ref V, I, P; DUT raw V, I, P |
| **P2** | ~2000 W | Ref V, I, P; DUT raw V, I, P |
| **P3** | ~3000 W | Ref V, I, P; DUT raw V, I, P |
| **P4** | 2000 W held for 30 minutes | Ref energy, DUT `energy` delta |

### 1.4 The arithmetic

**Voltage — single-point ratiometric gain, zero offset.**
The divider is a ratio; it has no offset term worth modelling, and forcing one
through the origin avoids inventing an offset out of measurement noise.

```
gain_V = V_ref(P2) / V_raw(P2)
```

Verify at P1 and P3 with the same gain. If the residual at P1 or P3 exceeds the
acceptance limit, the divider has a bad resistor or the ADC path is non-linear —
that is a board fault, not something a second point fixes.

**Current — two-point linear fit across P1 and P2.**
Two points here because the burden resistor tolerance and the CT's low-end
non-linearity both matter.

```
gain_I   = (I_ref(P2) - I_ref(P1)) / (I_raw(P2) - I_raw(P1))
offset_I =  I_ref(P1) - gain_I * I_raw(P1)
```

If `|offset_I|` exceeds **0.05 A (TCB)**, do not accept it — an offset that large is
a wiring or shielding problem (CT lead routed against a live conductor is the usual
cause) and baking it into a constant hides it.

**Power — single-point gain at P2, verified at P1 and P3.**

```
gain_P = P_ref(P2) / P_raw(P2)
```

Power gain should come out within **0.5 %** of `gain_V × gain_I`. If it does not, the
chip is seeing a phase error between its voltage and current channels — check that
the CT is on the same phase as the voltage tap (`wiring-and-pinmap.md` §4.3) before
touching a constant.

**Energy — no separate constant.** Energy is the integral of power; if power is
within tolerance and the integration is correct, energy follows. P4 is a *check*, not
a fit. An energy error with a passing power figure means a timing or accumulation
bug, and it goes to firmware, not to calibration.

These land as ESPHome `calibrate_linear` filters, expressed as `raw -> actual`, **on
top of** the schematic constants of §1.0 — never instead of them. The
`legacy_mode`/`resistor_*` block is what makes the raw figure nearly right; the filters
below trim the remainder.

**Where they go, now that there is one metering block for the whole product.** A trim
that belongs to a *batch* is added to `firmware/packages/metering.yaml` and every meter
inherits it. A trim that belongs to *one meter* — a DB module whose meter A and meter B
were fitted with different CTs — has no hook yet: add the datapoints as substitutions
in `metering.yaml` (identity defaults, e.g. `v_cal_p2: "1.0 -> 1.0"`) and pass the real
pair through the `vars:` of that meter's include, the same way the resistor values are
passed. No such hook is in the file today because no calibrated board exists yet, and a
knob nobody has turned is a knob nobody has tested. The shape is:

```yaml
sensor:
  - platform: bl0940
    uart_id: meter_a_uart       # illustrative -- the real block is metering.yaml
    legacy_mode: false          # never omit: the default is true
    resistor_shunt: 5.0         # mΩ  — CT equivalent, §1.0
    resistor_one: 0.51          # kΩ  — R1 is the SMALL leg
    resistor_two: 1950.0        # kΩ
    voltage:
      filters:
        - calibrate_linear:
            - 0.0 -> 0.0
            - 231.8 -> 229.4        # V_raw(P2) -> V_ref(P2)
    current:
      filters:
        - calibrate_linear:
            - 0.881 -> 0.870        # P1
            - 8.792 -> 8.703        # P2
    power:
      filters:
        - calibrate_linear:
            - 0.0 -> 0.0
            - 2038.0 -> 1996.0      # P2
```

*(Values illustrative. The real ones come off the bench.)*

### 1.5 Acceptance criteria

A unit passes only if **every** line passes. There is no "close enough" column.

| Measurement | Condition | Acceptance | Fail means |
|---|---|---|---|
| Voltage | at P1, P2, P3 | within **±0.5 % of reading or ±1.0 V, whichever is larger** | Divider fault, ADC path fault |
| Current | at P1 | within **±1.5 %** | CT low-end non-linearity, burden tolerance |
| Current | at P2, P3 | within **±1.0 %** | Gain fault |
| Active power | at P1 | within **±2.0 %** | Low-end noise |
| Active power | at P2, P3 | within **±1.0 %** | Gain or phase fault |
| Energy | P4, 30 min at 2.000 kW | DUT delta **1.000 kWh ± 0.010 kWh** | Integration or timing fault → firmware |
| Anti-creep, P0 | load bank off | `current` publishes **exactly 0.0 A**, `power` publishes **exactly 0.0 W** | Thresholds (`ANTI_CREEP_A = 0.02`, `ANTI_CREEP_W = 1.0`) not applied |
| Anti-creep, P0b | ~5 W LED lamp | `power` publishes a **non-zero** figure | Anti-creep threshold is set too high and is swallowing real loads |
| Sign | all points | power **positive** | CT reversed — turn the clamp around, do not negate in software |
| Warm-up drift | end of session, repeat P2 | within **±0.5 %** of the original P2 | Thermal problem in the enclosure |
| Internal temperature | end of session | rise **≤ 15 °C** above ambient **(TCB)** | Ventilation |
| **Config sanity**, before P0 | read back the device config | `legacy_mode` is **false**; `resistor_one` < `resistor_two`; `resistor_shunt` matches the fitted burden | Wrong constants — §1.0. Fix and reflash; do **not** absorb it into a gain |
| **Resulting gains** | after §1.4 | every `calibrate_linear` gain within **0.9–1.1** | A gain outside this band is compensating for a design mismatch, not a tolerance. Near **1.92** specifically means `legacy_mode` was left at its default |

For a **db_module**, run the whole sequence **twice**, once for meter A and once for
meter B. They are separate chips on separate UARTs with separate CTs; a shared result
is not a result.

### 1.6 Per-batch constants: when they are legitimate

The board's own error sources are small and tight if the BOM is respected: 0.1 %
divider resistors, 0.1 % / 25 ppm burden. **The CT is the loose term** — a split-core
100 A : 50 mA clamp of this class carries a ratio tolerance around **±3 %**, unit to
unit. That is three times the acceptance limit for power, so a batch constant is only
meaningful for a **board + CT pair**, never for a bare board.

**Procedure per incoming batch (one batch = one purchase lot of boards, or one
purchase lot of CTs — whichever changed):**

1. Fully calibrate **max(5, 10 % of the lot)** units, chosen at random across the lot,
   using the full §1.3–§1.4 sequence.
2. Compute for each constant the mean and the spread `(max − min) / mean`.
3. **Adopt the batch mean only if:**
   * voltage gain spread ≤ **0.5 %**, and
   * current gain spread ≤ **1.0 %**, and
   * power gain spread ≤ **1.0 %**.
4. If adopted: every remaining unit still gets a **single-point verification at P2**
   with the batch constants loaded, and must pass the §1.5 limits. Any unit that
   fails gets a full individual calibration and is recorded as such.
5. If the spread is wider than step 3 allows, **calibrate 100 % of the lot.** Do not
   widen the threshold; a wide spread is telling you something about the supplier.
6. CTs ship as a **serial-matched pair** with their module. The module serial and the
   CT batch code are both on the enclosure label and both in the record. A CT swapped
   in the field invalidates the current and power constants — see §1.8.

### 1.7 Recording against the device serial

Every calibration, adopted-batch or individual, produces one immutable record.
Written to `tools/calibration/records/<serial>.json` and committed. The enclosure
carries a printed label with the serial and a QR code pointing at the record.

```json
{
  "serial": "VYZ-DB-2026-000418",
  "device_type": "db_module",
  "mac": "A4:CF:12:9B:3E:70",
  "firmware": "0.1.0",
  "board_lot": "DBM-R2-L07",
  "ct_lot": "SCT013-000-L22",
  "meter": "a",
  "method": "batch_mean_verified",
  "batch_id": "CAL-2026-W11-DBM-A",
  "operator": "TSK",
  "date": "2026-03-14T11:22:05+05:30",
  "reference": {
    "instrument": "Yokogawa WT310E",
    "serial": "91K812345",
    "cal_due": "2026-09-30"
  },
  "ambient_c": 29.4,
  "supply_waveform": "sine",
  "bl0940": {
    "legacy_mode": false,
    "reference_voltage": 1.218,
    "resistor_shunt_mohm": 5.0,
    "resistor_one_kohm": 0.51,
    "resistor_two_kohm": 1950.0,
    "derived": {"uref": 17158.9, "iref": 1330065.7, "pref": 3565.523, "eref": 30603.134}
  },
  "points": [
    {"id": "P0",  "ref_w": 0.0,    "dut_w": 0.0,    "dut_a": 0.0},
    {"id": "P0b", "ref_w": 5.1,    "dut_w": 5.4,    "dut_a": 0.024},
    {"id": "P1",  "ref_v": 229.8, "ref_a": 0.870, "ref_w": 199.4,  "raw_v": 232.1, "raw_a": 0.881, "raw_w": 203.6},
    {"id": "P2",  "ref_v": 229.4, "ref_a": 8.703, "ref_w": 1996.0, "raw_v": 231.8, "raw_a": 8.792, "raw_w": 2038.0},
    {"id": "P3",  "ref_v": 228.9, "ref_a": 13.09, "ref_w": 2996.0, "raw_v": 231.3, "raw_a": 13.22, "raw_w": 3059.0}
  ],
  "constants": {"gain_v": 0.98965, "gain_i": 0.98988, "offset_i": 0.0021, "gain_p": 0.97939},
  "residuals_pct": {"v_p1": 0.12, "v_p3": -0.09, "i_p1": 0.31, "i_p3": -0.44, "p_p1": 1.02, "p_p3": -0.38},
  "energy_check": {"minutes": 30, "ref_kwh": 1.0000, "dut_kwh": 1.0043},
  "internal_temp_rise_c": 11.2,
  "result": "PASS"
}
```

A record with `"result": "PASS"` and any residual outside §1.5 is a process failure
and must be caught by the checker that runs over these files, not by a human reading
them.

**`"bench"` — where the numbers came from.** `tools/calibrate.py` adds one field the
example above does not carry:

```json
"bench": {"source": "simulator (a virtual BL0940 with a deliberate gain error)",
          "simulated": true}
```

The document assumes a bench because it is a bench procedure, but the tool can run
the whole of §1 against the simulator with no board in the room, and a file that
cannot say which it was is a certificate for a serial nobody metered — one that a QR
code on an enclosure resolves to, and one that `write_record`'s immutability rule
will then cite to refuse that board's *real* calibration as a duplicate. So a
simulator run says so in the file, `calibrate.py bl0940` warns at the moment it
writes one into this directory, and `calibrate.py check-records` refuses it here
while treating it as ordinary output of a rehearsal anywhere else (`--records`).

### 1.8 Field verification at commissioning, and after any CT change

You cannot re-calibrate in a customer's house — there is no reference there. You can
prove the install is sane, and you must.

1. Switch a **known nameplate load** (the geyser is ideal, its rating is printed on
   it) and let it settle 60 s.
2. Clamp the same conductor with the true-RMS clamp. Compare with `meter_*_current`.
   **Acceptance: within ±3 %** — wider than the bench limit because a Class 2 clamp
   is a Class 2 clamp.
3. Compare `meter_*_power` against `nameplate kW`. **Acceptance: within ±10 %.**
   Wider still, because nameplate ratings are nominal and mains voltage is not.
4. Confirm the sign is **positive**.
5. Switch everything off on that circuit. **Acceptance: current 0.0 A and power
   0.0 W exactly.** A residual reading with nothing running means the CT is around
   the wrong conductor or is picking up a neighbouring cable.
6. **If a CT was replaced in the field, the current and power constants are void.**
   Fit the replacement, repeat steps 1–5, and if step 3 misses by more than ±10 % the
   module goes back to the bench with its new CT. Record the CT change against the
   serial.

### 1.9 Grid-side sense check (db_module only)

Part of the same bench pass, because it shares the ADC path.

| Check | Method | Acceptance |
|---|---|---|
| `grid_voltage` accuracy | Compare with the reference at nominal mains | **±2 V (TCB)** |
| `grid_frequency` | Compare with the reference | **±0.05 Hz** |
| Mains-loss detection latency | Open the grid-side supply, time to `grid_voltage = 0.0` | **≤ 200 ms** |
| **Zero, not unavailable** | With the grid side dead | `grid_voltage` publishes **exactly `0.0`**, never `unavailable`. Zero volts on the mains side is a true reading; `unavailable` there would mean the sensor failed, which is a different fault. |
| Independence from the load side | Grid side dead, inverter carrying the load side | `grid_voltage` stays 0.0 while `meter_a_current` keeps publishing | 
| Modified-sine behaviour | Feed the load side from a modified-sine inverter | `meter_a_voltage`, `meter_a_power` publish **`unavailable`**; `meter_a_current` keeps publishing a number. **Both halves must be true** — a unit that goes fully silent has a bug, and a unit that reports voltage has a worse one. |

---

## 2. mmWave zone tuning

Assumes an **LD2410C**: 9 range gates numbered 0–8, **0.75 m per gate**, 0–6.0 m
total; independent **moving** and **still** sensitivity per gate (0–100); a
configurable maximum moving gate and maximum still gate; and an absence ("no-one")
duration. **(TCB: if the LD2412 ships instead, it is 14 gates of 0.5 m and the gate
table below is rebuilt — the procedure is unchanged.)**

Gate geometry, wall-mounted at 1.2–1.5 m with the boresight across the room:

| Gate | Covers |
|---|---|
| 0 | 0.00 – 0.75 m |
| 1 | 0.75 – 1.50 m |
| 2 | 1.50 – 2.25 m |
| 3 | 2.25 – 3.00 m |
| 4 | 3.00 – 3.75 m |
| 5 | 3.75 – 4.50 m |
| 6 | 4.50 – 5.25 m |
| 7 | 5.25 – 6.00 m |
| 8 | beyond 6.00 m |

`gate(d) = floor(d / 0.75)`.

**Ceiling mount invalidates this table.** Pointing down, the floor lands at gate 1–2
and a seated person presents a much smaller radial target. If you ceiling-mount, you
build the table from measured distances first and only then start at §2.2.

### 2.1 Live readout

Open the device's entities and watch them directly — not a dashboard card, the raw
entities:

`mmwave_presence`, `mmwave_moving`, `mmwave_still`, `mmwave_moving_distance` (cm),
`mmwave_still_distance` (cm), `mmwave_detection_distance` (cm),
`mmwave_moving_energy` (%), `mmwave_still_energy` (%),
plus `pir`, `illuminance`, `temperature`, `humidity`.

> **Two corrections to the rest of §2, which was written against a planned entity set
> rather than the shipped LD2410.** There is **no `mmwave_distance`** — the LD2410
> reports three distances and the firmware publishes all three; wherever a step below
> says "`mmwave_distance`", read **`mmwave_still_distance`** for bleed-through work
> (a neighbour through a partition is a *still* return) and `mmwave_moving_distance`
> for walk tests. There is **no `mmwave_target_count`** at all — it is an LD2450
> sensor and this product ships the LD2410 — so every acceptance line phrased as
> "`mmwave_target_count` = 0" is satisfied by `mmwave_presence` = false, and
> "`mmwave_target_count` ≥ 1" by `mmwave_presence` = true. The procedures and the
> numbers are unaffected; only the entity names are.
>
> Also note that ESPHome's `ld2410` platform applies a default **`settle: 1000ms`**
> filter to every binary sensor. Veyviz overrides it to `filters: []` — dwell belongs
> to the hub — so the latency figures in §2.9 are measured against a node with **no**
> settle filter. A stock LD2410 config would read ~1 s slower on every one of them.

The node publishes **raw values only** — no occupancy state machine, no lux
thresholds, no dwell logic. What you tune here is the sensor, and only the sensor.

### 2.2 Step 1 — Empty-room baseline (10 minutes)

1. Everybody out of the room **and out of radar reach**, which includes the space
   behind any thin partition, plywood door or plasterboard wall within 6 m.
2. Ceiling fan **off**, AC **off**, curtains still, doors closed.
3. Watch for **60 s**. Record the **maximum** `mmwave_moving_energy` and
   `mmwave_still_energy` seen at each gate, and the maximum `mmwave_target_count`.

| Gate | 0 | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 |
|---|---|---|---|---|---|---|---|---|---|
| baseline moving | | | | | | | | | |
| baseline still | | | | | | | | | |

**Acceptance for this step:** `mmwave_target_count` = 0 and `mmwave_presence` = false
for the full 60 s with factory defaults. If it is not, something is moving in the
room or through a wall; find it before configuring anything. Configuring around an
unidentified target is how you end up with a node that cannot see a real person.

### 2.3 Step 2 — Maximum distance

1. Measure, with the tape, the distance from the sensor face to the **far wall** along
   the boresight. Record it.
2. Measure the distance to **any thin partition** in the beam. Record it and its gate.
3. Set `max_move_distance_gate` and `max_still_distance_gate` to
   **`gate(far_wall_distance)`** — the gate containing the far wall, never beyond it.
4. **If a thin partition is closer than the far wall, the max gate is
   `gate(partition_distance) − 1` instead.** Range you do not need is range that
   costs you a false positive.

Record: far wall ______ m → gate ______; partition ______ m → gate ______;
**max gate set to ______**.

### 2.4 Step 3 — Per-gate sensitivity

For each gate up to the max:

```
moving_threshold[g] = max( baseline_moving[g] + 15, 20 )
still_threshold[g]  = max( baseline_still[g]  + 15, 25 )
```

The `+15` is headroom over the observed noise; the floors of 20 and 25 stop you
setting a threshold below the sensor's own noise, which produces a node that triggers
on nothing at all. **(TCB: margin 15 and the floors 20/25 are the design values;
confirm against the first ten real rooms and revise here, not per-site.)**

Gates **above** the max gate: set both thresholds to **100** (maximum insensitivity).
Belt and braces alongside the max-gate limit, and it costs nothing.

### 2.5 Step 4 — Empty-room hold test

Room empty, fans and AC off. Watch **120 s**.

**Acceptance: 0 presence events across 3 consecutive 120 s trials.**
Any single event fails the whole step. Go back to §2.4 and raise the threshold at the
gate the event reported.

### 2.6 Step 5 — Air movement test

Room empty. Ceiling fan on **maximum**, AC on **high, vanes swinging**, for **5
minutes**.

**Acceptance: 0 presence events.**

A failure here is almost never a threshold problem — it is aim. The radar is looking
at the blade path or the AC discharge, both of which are genuinely moving objects.
**Re-mount or re-aim.** Raising thresholds until a spinning fan stops registering also
raises them past a breathing person.

### 2.7 Step 6 — Neighbour bleed-through

This is the failure this product is most often returned for, and it is completely
reproducible: bleed happens when the partition is thin **and** the configured range
reaches past it. It is not random and it is not "radar being radar".

**With a helper (preferred — same house, e.g. `bed1`/`bed2`):**

1. Room under test **empty**. Helper goes into the adjacent room across the partition.
2. Helper **walks** for 60 s, then **sits still** for 60 s. Repeat 3 times.
3. Watch `mmwave_presence`, `mmwave_target_count` and, critically,
   `mmwave_distance`.

**Acceptance: 0 presence events, `mmwave_target_count` stays 0, across all 3 trials.**

**The tell:** a bleed target reports a `mmwave_distance` **greater than the measured
distance to the near face of the partition**, and it clusters tightly — the same
20–30 cm band every time, because it is the same wall. A genuine in-room target moves
across gates. If you see presence with a distance beyond the partition, it is bleed;
you do not need to debate it.

**Fixes, in this order. Stop at the first one that passes:**

1. **Reduce the max gate** below the partition: `max_gate = gate(partition_distance) − 1`.
   Cheapest, most reliable, and costs you only range you did not want.
2. **Raise the thresholds at the partition gate** to `observed_bleed_energy + 10`, on
   both moving and still. Use this when the partition is at the far end of a room you
   genuinely need covered to that depth.
3. **Re-aim or re-mount.** Rotate the node so the partition is off-boresight, or move
   it to the opposite wall so its far wall is masonry. This is the only real fix when
   the partition sits at the same distance as a legitimate target (a bed against a
   shared wall) — no threshold can separate two targets at the same range.

**Without a helper (an actual neighbour you cannot control — apartments):**
leave the node recording for 24 hours and pull the history. **Any presence event whose
`mmwave_distance` exceeds the measured distance to the far wall is bleed by
definition** — there is no floor out there to stand on. Count them, apply the fixes,
record again for 24 hours. Acceptance: **0 such events in 24 hours.**

### 2.8 Step 7 — Stationary hold

The counter-test. §2.5–§2.7 all reward insensitivity; this one is what stops you
tuning the node into uselessness.

For **each** position a person actually occupies in that room — the bed, the sofa, the
desk chair, the far corner:

1. Person sits or lies **completely still** for **10 minutes**. Reading a phone is
   allowed; that is what real stillness looks like. Getting up is not.
2. Watch `mmwave_presence` and `mmwave_still_energy`.

**Acceptance, per position:**

| Check | Limit |
|---|---|
| `mmwave_presence` true | **100 % of the 10 minutes — zero dropouts** |
| `mmwave_still_energy` ≥ `still_threshold[gate] + 10` | **≥ 95 % of samples** |
| `mmwave_target_count` ≥ 1 | 100 % of samples |

A dropout of even one sample fails. In service that dropout is the lights going off on
somebody reading in bed, which is the complaint that gets the product removed.

**If it fails:** lower `still_threshold` at that gate **by 5**, and — this is the part
people skip — **re-run §2.5, §2.6 and §2.7 from the top.** Lowering a still threshold
to hold a stationary person is exactly the change that re-opens bleed-through.

**The configuration is only accepted when one single parameter set passes §2.5, §2.6
and §2.7 together.** A parameter set that passes them one at a time, with edits in
between, has not passed anything.

### 2.9 Step 8 — Latency and release

| Check | Method | Acceptance |
|---|---|---|
| Entry detection | Walk in through the door at normal pace | `mmwave_presence` true within **2 s** |
| PIR | Same walk-in | `pir` true within **3 s** |
| PIR release | Stand still after entering | `pir` false within `hold_s` **+ 2 s** (default `hold_s` = 5 s) |
| Absence release | Leave and close the door | `mmwave_presence` false within `absence_delay` **+ 5 s** |
| Walk-through, no dwell | Cross the room without stopping | Presence rises and clears; no lingering target after `absence_delay` |

Default `absence_delay`: **30 s** for lighting rooms, **120 s** for bedrooms **(TCB
against real installs)**. Longer in a bedroom because the cost of a false clear
(lights off on a sleeping person) is much higher than the cost of a slow clear.

### 2.10 Step 9 — Ambient sensors on the same node

| Check | Method | Acceptance |
|---|---|---|
| `illuminance` | Reference lux meter held at the sensor face, three levels: dark, ~300 lx, bright daylight | **±10 % or ±10 lx, whichever is larger**, at the 300 lx point |
| Daylight precondition | Midday, curtains as the customer normally keeps them | Living room `illuminance` **> 300 lx**. If it does not reach 300 lx, say so at handover: the daylight-suppression rule will not fire in that room and the lights will come on in the afternoon. That is a room fact, not a fault. |
| `temperature` | Reference thermometer, same position, settled 10 min | **±0.5 °C** |
| `humidity` | Reference hygrometer | **±5 % RH** |
| Self-heating | Compare with a reference 1 m away | Node reads no more than **+1.0 °C** above the reference. More than that means the node is mounted above a lamp or in a sealed box. |

### 2.11 Recording the result

Per node, into the device config, alongside the measured baselines that justified it.
The baselines are what make the next engineer's life possible: without them, the
thresholds are magic numbers.

```yaml
presence_bed1:
  room: bed1
  mount: wall
  mount_height_m: 1.35
  boresight_to_far_wall_m: 3.9
  thin_partition_m: 3.2          # shared wall with bed2
  mmwave_max_distance_cm: 300    # gate 3 == gate(3.2) - 1
  absence_delay_s: 120
  moving_threshold: [45, 40, 35, 35, 100, 100, 100, 100, 100]
  still_threshold:  [40, 35, 30, 30, 100, 100, 100, 100, 100]
  bleed_rooms: [bed2]
  baseline_moving:  [22, 20, 18, 17,  16,  15,  15,  14,  14]
  baseline_still:   [20, 18, 15, 14,  14,  13,  13,  12,  12]
  tuned_by: "RJ"
  tuned_at: "2026-03-14T16:40:00+05:30"
  tests: {empty_hold: pass, air_movement: pass, bleed: pass, still_hold: pass}
```

---

## 3. Utility node — ultrasonic commissioning

Not a calibration; a geometry measurement plus a set of checks. Do it with the tank
accessible and the lid open, because you will not want to go back up.

1. Measure and record `height_cm` (tank internal height, sensor face to tank floor)
   and `sensor_offset_cm` (sensor face to maximum water level). **`sensor_offset_cm`
   must be ≥ 20 cm** — the JSN-SR04T's blind zone.
2. With the tank at a known level, compare `tank_distance` against a tape measurement.
   **Acceptance: ±2 cm**, on the median-filtered value (5 samples), read three times a
   minute apart.
3. Check the filter is doing its job: `tank_distance` must vary by **≤ 3 cm** over 60 s
   on a still tank. More than that means the sensor is over the inflow, is not
   perpendicular, or has condensation in the transducer.
4. Out-of-range behaviour: hold a board 10 cm from the face → `tank_distance` and
   `tank_level` must publish **`unavailable`**, not a clamped number. Repeat with the
   sensor pointed at open sky (> 400 cm) → **`unavailable`** again.
5. `tank_level` cross-check at a known fill: computed percentage within **±3 %** of
   `(height − distance + offset) / height`.
6. Interlocks, both of them, with the pump commanded on:
   * Source dry → `pump` (commanded intent) stays **on**, `pump_running` (contactor
     aux) goes **off**, `pump_lockout` = `dry_run`, event `pump.dry_run_blocked`
     logged. The command must reach the interlock; the interlock is what refuses.
   * Level ≥ 98 % → `pump_running` off, `pump_lockout` = `overflow`, event
     `pump.overflow_blocked` logged.
   * **The disagreement between `pump` and `pump_running` is the observable.** If they
     agree during a lockout, the wiring of the aux contact is wrong and the whole
     safety story is unverifiable.
7. Mechanical backstops: lift the tank high float by hand → the contactor must drop
   out **independently of the firmware**. Prove it with the node's WiFi pulled.
