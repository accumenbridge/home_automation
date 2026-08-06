# Veyviz — Wiring and Pin Map

**Audience:** the electrician doing the installation, and the hardware engineer who
has to sign the board off. Everything here is a constraint, not a preference.
Where a number depends on hardware that has not reached the bench yet it is
marked **(TCB)** — *to confirm on first bench unit*.

**Applies to:** all Veyviz nodes — ESP32-C3-MINI-1 (PCB antenna) or
ESP32-C3-MINI-1U (u.FL, external antenna), 4 MB flash, no PSRAM, ESPHome
2025.5.0, Veyviz firmware 0.1.0.

---

## 0. Safety, before anything else

1. **Every Veyviz mains board is non-isolated.** The board common (the ESP32's
   GND) is bonded to **neutral**, because the voltage divider and the BL0940
   reference it. There is no isolation barrier between the MCU and the mains.
2. Never connect a USB cable, a scope probe, or a UART adaptor to a board that is
   energised. Isolate at the MCB, prove dead, then connect. A grounded laptop on a
   neutral-referenced board is a short from neutral to earth through your USB port.
3. Board common is **not** earth. Never bond it to the earth bar.
4. Work on the distribution board is done with the main switch off and locked, and
   with the inverter's own output isolated as well. **Switching the mains off does
   not de-energise an inverter-backed DB.** This is the single most common way
   installers get hurt on this product.
5. The DB module and its contactors are DIN-mounted inside the DB enclosure with
   the cover refitted. No Veyviz mains board is ever left with terminals exposed.

---

## 1. What the module actually gives you

ESP32-C3-MINI-1 exposes exactly these GPIOs:

```
GPIO0  GPIO1  GPIO2  GPIO3  GPIO4  GPIO5  GPIO6  GPIO7  GPIO8  GPIO9  GPIO10
GPIO18 GPIO19 GPIO20 GPIO21
```

Fifteen pins. Four of them are spoken for before the product design starts, and one
more is unusable. The working budget is **ten pins per node**, and every device type
below has to fit inside it. That is why there are shift registers on the switch
module and why the DB module gives up its serial console.

### 1.1 The unavailable and reserved pins

| Pin(s) | Status | Why |
|---|---|---|
| **GPIO11–GPIO17** | **Do not exist on this module** | They are bonded inside the package to the embedded 4 MB SPI flash. GPIO11 is VDD_SPI (the flash supply rail); GPIO12–17 are SPIHD / SPIWP / SPICS0 / SPICLK / SPID / SPIQ. They are not brought out to any pad of the MINI-1. A schematic that references GPIO13 is a schematic for a different module. |
| **GPIO2** | **Unavailable — do not use** | Strapping pin. It is sampled at reset and **must be HIGH** for the chip to boot from flash. Any external circuit that can hold it low at reset — a relay driver with a pull-down, a wall switch closed to GND, a sensor that idles low — produces a node that never boots. In the field that looks like a dead device on the customer's wall, and it is only "dead" while the switch is in one position, so it is diagnosed as intermittent. We refuse it entirely: GPIO2 gets a 10 kΩ pull-up to 3V3 and **no other connection**, on every board. |
| **GPIO8** | Strapping — 10 kΩ pull-up fitted, but see the correction below | Sampled at reset. Must be HIGH **to enter download boot**; it is *not* consulted on a normal SPI boot. With no external pull it floats, so holding BOOT may fail to drop the chip into download mode — a node that is awkward to reflash on the bench, not a node that fails to run. The 10 kΩ pull-up to 3V3 stays, for flashability. Because it is held high at reset, the only load it may drive is the **status LED wired active-LOW** (LED anode to 3V3 through 1 kΩ, cathode to GPIO8) — the LED is therefore dark at reset and during download boot, which is also the correct visual behaviour. |
| **GPIO9** | Strapping — reserved for the BOOT / config button | Has the internal weak pull-up at reset, so it is the one strapping pin that is safe to take to GND through a momentary button. It is the download-mode button at manufacture and the **factory-reset button (5-second hold)** in the field, matching `VirtualDevice.factory_reset()`. Nothing else is ever wired to GPIO9. |
| **GPIO18 / GPIO19** | Reserved: USB D− / D+ | USB Serial/JTAG. Used for factory programming and for the log console on nodes that have given up UART0. Using them as ordinary GPIO permanently costs you USB recovery on a board you cannot easily open. Leave them on the programming pads and nowhere else. |
| **GPIO20 / GPIO21** | UART0 RX / TX — the console, **unless the device needs the second UART** | On the DB module these carry the second BL0940 and the console moves to USB CDC (`logger: hardware_uart: USB_SERIAL_JTAG`). On every other device type they are console test-points only, not routed to a terminal. |

> The chip's documented internal pull state at reset for GPIO2 and GPIO8 is not
> something any Veyviz board relies on. Both get external resistors. A design that
> depends on an undocumented-in-practice internal pull is a design that fails on
> one silicon revision.

#### Correction to the project brief's pin map

Three claims in the original brief did not survive checking against the ESP-IDF
and esptool sources. They are recorded here because a wiring document that
silently disagrees with the brief is worse than one that says which is right.
See `docs/esphome-fidelity.md` for the traced evidence.

| Brief says | Actually | Consequence if believed |
|---|---|---|
| "GPIO 8 status LED, 10k pull-up **MANDATORY** (strapping pin)" | GPIO8 gates *download-mode entry only*; a normal boot ignores it. Boot mode is chosen by **GPIO9** (internal 45 kΩ pull-up, BOOT button to GND). The pull-up on GPIO8 is worth fitting for reliable flashing — it is not what makes the node boot. | Someone debugging a dead node chases GPIO8 when the fault is elsewhere, and nobody fits the **10 kΩ pull-down on GPIO9** that a BOOT button actually wants. |
| "GPIO 11–17 are internal flash" | True of 12–17. **GPIO11 is VDD_SPI** and ESPHome *silently accepts it* — no compile error. | A config that builds cleanly and then fails only on hardware. This is the worst failure shape we have: it passes CI. |
| Pin map assigns GPIO20/21 to the BL0940 without comment | GPIO20/21 **is UART0, the log console**. Taking it for the second meter is legitimate but costs the serial console, so the logger must move to USB CDC. | A device that compiles, runs, and has no diagnostics on the one interface an installer reaches for first. |

### 1.2 Analog

* **ADC1 = GPIO0, GPIO1, GPIO2, GPIO3, GPIO4.** Usable with the radio on.
* **ADC2 = GPIO5.** **Unusable while WiFi is active.** Every Veyviz node keeps the
  radio up permanently, so ADC2 does not exist for us. GPIO5 is therefore spent on a
  digital function on every device type — never on a sensor.
* Net: an analog input must be on **GPIO0, GPIO1, GPIO3 or GPIO4** (GPIO2 being
  excluded by §1.1). There are exactly four analog-capable pins on this product.
* GPIO0/GPIO1 are the optional 32 kHz crystal pads (XTAL_32K_P/N). No Veyviz board
  fits that crystal, so both are free for general use.

### 1.3 Mandatory external components (all boards)

| Where | Component | Reason for it |
|---|---|---|
| GPIO8 → 3V3 | 10 kΩ, 1 % | Strapping. See §1.1. **Mandatory.** |
| GPIO2 → 3V3 | 10 kΩ, 1 % | Strapping, pin otherwise unconnected. |
| GPIO9 → button → GND | button only; 100 nF to GND | Internal pull-up is sufficient; the cap kills contact bounce into the ROM bootloader. |
| **BL0940 TX → MCU RX line** | **4.7 kΩ pull-up to 3V3** | **The BL0940's UART TX pin is open-drain.** With no pull-up the line floats: you get either nothing at all or intermittent frames whose checksum fails, which the firmware correctly reports as `UNAVAILABLE` metering. It is the number-one cause of "the energy readings come and go". **Mandatory, 4.7 kΩ, placed within 10 mm of the BL0940.** |
| Every relay/contactor driver input | 10 kΩ pull-**down** to GND | During reset and during the ~150 ms before firmware runs, every ESP32 GPIO is a high-Z input. Without the pull-down the driver input floats and a coil can pick up. The pull-down is what makes "fail-open" true *in hardware*, before any code exists. |
| ESP32 3V3 rail | 470 µF bulk at the SMPS + 100 µF + 100 nF within 10 mm of the module | A WiFi TX burst coincident with a relay coil pulse is a ~500 mA step. Undersized bulk shows up as random reboots that correlate with switching — see `runbook.md` §1. |
| I²C SDA / SCL (where fitted) | 4.7 kΩ each to 3V3 | Standard. Distinct from the BL0940 pull-up; both happen to be 4.7 kΩ. |
| Mains input to the SMPS | 250 V 275 Vac MOV + 500 mA slow-blow fuse | Kerala LT supply sees regular surges. The fuse protects the customer's DB, not the module. |

Power supply, all mains-fed nodes: **HLK-PM01 (5 V, 3 W)** → 3.3 V LDO. 5 V drives
the pilot relays and the level shifters; 3V3 drives the module and the sensors.
**(TCB: confirm the 3 W part holds up with WiFi TX + two coils pulsed together; the
fallback is HLK-PM03 at 5 W.)**

### 1.4 Antenna variant

| Device | Module variant | Why |
|---|---|---|
| DB module | **ESP32-C3-MINI-1U** + u.FL pigtail to an external 2.4 GHz antenna mounted **outside** the DB enclosure | A metal DB enclosure is a Faraday cage. A PCB antenna inside one loses 15–25 dB and the node lives permanently on the edge of association. The survey records DB enclosure material for exactly this reason. |
| Utility node, gate node | ESP32-C3-MINI-1U + external antenna | Pump rooms and gate pillars are far from the AP and often behind concrete. |
| Switch module, presence node | ESP32-C3-MINI-1 (PCB antenna) | Fits the enclosure; the mount points are inside living space. Keep a 6 mm keep-out around the antenna and no copper, no metal plate screw, and no mains conductor under it. |

---

## 2. Pin allocation, all device types

One table so that a firmware change on one device type cannot silently break another.
`—` means unused on that device; unused pins are left unconnected except GPIO2, which
always carries its pull-up.

| GPIO | db_module | switch4 | presence | utility | gate |
|---|---|---|---|---|---|
| 0 | Zero-cross opto in (grid side) | 595 SER (relay data) | spare / ext. reed input | spare | Wiegand D0 |
| 1 | Grid voltage divider → ADC1 | 595+165 SRCLK | IR receiver (TSOP38238) | Tank pressure ADC (opt.) | Wiegand D1 |
| 2 | **NC, 10k pull-up** | **NC, 10k pull-up** | **NC, 10k pull-up** | **NC, 10k pull-up** | **NC, 10k pull-up** |
| 3 | Contactor K1 drive | 595 RCLK (latch) | IR transmit LED | Ultrasonic TRIG | Barrier OPEN relay |
| 4 | Contactor K2 drive | 595 OE̅ (10k pull-up) | mmWave UART1 RX | Ultrasonic ECHO (divided) | Barrier CLOSE relay |
| 5 | Contactor K3 drive | 165 PL̅ (load) | mmWave UART1 TX | Pump contactor drive | Loop detector in |
| 6 | Contactor K4 drive | 165 QH (serial in) | I²C SDA | Contactor aux contact in | Photocell in (**NC loop**) |
| 7 | BL0940-A UART1 TX | BL0940 UART1 TX | I²C SCL | Tank high float (backstop) | Limit switch: fully open |
| 8 | **Status LED, 10k pull-up** | **Status LED, 10k pull-up** | **Status LED, 10k pull-up** | **Status LED, 10k pull-up** | **Status LED, 10k pull-up** |
| 9 | **BOOT / factory reset** | **BOOT / factory reset** | **BOOT / factory reset** | **BOOT / factory reset** | **BOOT / factory reset** |
| 10 | BL0940-A UART1 RX **(4k7)** | BL0940 UART1 RX **(4k7)** | PIR OUT | Source low-level probe | Limit switch: fully closed |
| 18 | USB D− | USB D− | USB D− | USB D− | USB D− |
| 19 | USB D+ | USB D+ | USB D+ | USB D+ | USB D+ |
| 20 | BL0940-B UART0 RX **(4k7)** | UART0 console pad | UART0 console pad | UART0 console pad | UART0 console pad |
| 21 | BL0940-B UART0 TX | UART0 console pad | UART0 console pad | UART0 console pad | UART0 console pad |

Only the DB module needs two hardware UARTs. On that board the ESPHome logger is
moved to `USB_SERIAL_JTAG` and **there is no serial console on the terminal block** —
diagnostics go over the native API or over USB with the board isolated.

---

## 3. Relay type: which channels MUST be fail-open

This is the rule the firmware enforces at construction time
(`RelayChannel.validate()` raises `UnsafeChannelConfig`), and it exists because it is
a wiring decision, not a configuration decision.

### 3.1 The rule

* A **latching (bistable) relay holds its contact position with no coil current.**
  It survives a power cut in whatever state it was left in. On a light that is
  correct and desirable: the outage ends, the light is back the way the customer
  left it.
* The identical behaviour on a **3 kW geyser is a hazard.** Power fails at 22:00
  with the geyser on. The family is asleep or the house is empty. Power returns at
  03:00 and a 3 kW element re-energises with nobody in the building — and, after a
  water cut, quite possibly in a dry tank. Nothing decided to do that. No code ran.
  The contact was simply still closed.
* Therefore: **any load that turns electricity into heat, or that must not start
  unattended, is wired to a monostable (non-latching, coil-held) relay or
  contactor, and its firmware channel is `RestoreMode.ALWAYS_OFF`.** When the supply
  goes, the coil drops out and the contact opens. There is no software in that path.

`HEATING_LOADS = {GEYSER, PUMP, MOTOR, AC}`. Firmware refuses to construct a latching
channel for any of them, and refuses any restore mode other than `ALWAYS_OFF`.

### 3.2 Applied to the hardware

| Device | Channel | Relay fitted | Permitted loads |
|---|---|---|---|
| **db_module** | K1–K4 | **Coil-held DIN contactor, always.** There is no latching option on this product. | Geyser, pump, AC circuit, motor, any sub-circuit. All four are fail-open by construction. |
| **switch4** | 1, 2, 3 | Bistable latching, 2-coil, 5 V, 16 A 250 Vac contact | Lights, fans, pooja lamp. `SENSE_ACTUAL` restore. |
| **switch4** | **4** | **Monostable fail-open, 5 V, 16 A 250 Vac** | The only channel on the switch module that may legally carry a geyser, pump, AC or motor point. `ALWAYS_OFF` restore. |
| **utility** | Pump | Pilot relay → coil-held contactor | Pump only. |
| **gate** | OPEN / CLOSE | Monostable, **dry contact only**, pulsed | Barrier controller input terminals. Never the barrier motor. |

The standard Living switch module is populated **L-L-L-N**. **(TCB: confirm the
bistable part's 25 ms pulse energy against the 5 V rail with two channels pulsed
inside one ESPHome loop iteration.)**

**Consequence of the pull-downs, and it is a real one:** across a *warm* reset — an
OTA update, a watchdog reset, the restart button — the driver pads return to their
reset default (input, no drive) for a few hundred milliseconds, so every coil-held
channel genuinely opens and re-closes. That is the correct and intended behaviour;
it is what "fail-open" means. Its side effect is that a fridge or an AC downstream of
a coil-held channel can be pushed into its compressor restart lockout (~3 minutes) by
a firmware update. Schedule OTA windows accordingly, and see `runbook.md` §0.3.

### 3.3 The socket trap — read this

`LoadKind.SOCKET` is **not** in `HEATING_LOADS`, so firmware will happily put a
general-purpose socket on a latching channel. That is correct for a TV point and
wrong for the 6 A socket in a bathroom or kitchen where somebody will eventually
plug in an immersion rod, an iron, or a room heater.

**Field rule: any general-purpose socket circuit whose future load you cannot
control goes on channel 4 (fail-open).** Firmware will not stop you doing otherwise.
Record the decision on the install survey.

### 3.4 Bistable relay drive

Two coils per relay: SET and RESET. Both are driven from the 74HC595 through a
ULN2803.

* Pulse width **25 ms**, minimum 10 ms. **Never a continuous drive** — the coil is
  rated for pulses and will burn.
* SET and RESET of the same relay must never be asserted in the same 595 word. The
  driver builds the word; the pattern is asserted in firmware and validated on the
  bench.
* A monostable channel uses its SET line as a continuous hold and leaves the RESET
  line unpopulated. Same board, two BOMs.
* 74HC595 **OE̅ is pulled HIGH by 10 kΩ** (outputs Hi-Z) and each ULN2803 input has
  its own 10 kΩ pull-down. Firmware shifts in a zero word, latches, *then* pulls
  OE̅ low (GPIO4). Between power-on and that moment no coil can pick up.

---

## 4. DB module (Assure) — distribution board control and metering

### 4.1 What is in the enclosure

* 4M-wide DIN enclosure for the Veyviz module itself **(TCB: 4M budgeted, may become
  6M with the second BL0940 and the antenna gland)**.
* One 2-pole 25 A contactor per switched circuit, 2M each. Three switched circuits =
  4M + 6M = **10M (180 mm) of free DIN width**. The survey asks for this number.
* Two split-core CTs on flying leads to the module's CT terminals.

### 4.2 Supply and reference

1. Feed the module from a **dedicated 6 A MCB on the inverter-backed rail**, so the
   node stays alive and keeps reporting through a mains outage. This is the whole
   reason the platform can tell a customer "the power is out at your house" instead
   of "the device is offline".
2. That MCB sits **downstream of the main RCCB**, so the module is protected. Accept
   the consequence: an RCD trip takes the module down too. That is a runbook case,
   not a wiring compromise.
3. **Neutral: connect the module's N terminal to the same neutral bar as the
   circuits it meters.** A neutral borrowed from another bar, another phase group, or
   the inverter's isolated neutral gives a voltage reading that is wrong by an
   unknown amount, and a power reading that is wrong by the cosine of an unknown
   angle.
4. Earth the DIN enclosure to the earth bar. Do not connect earth to the module's N
   or to any board terminal.

### 4.3 Three-phase installations

The module measures **one phase**. The voltage tap, the grid-side divider and **both
CTs must be on the same phase.** A CT on R-phase with a voltage tap on Y-phase
produces a power reading multiplied by cos(120°) = −0.5 — a large, stable, entirely
plausible-looking negative number. Record the phase letter on the survey and write it
on the enclosure label.

### 4.4 Contactor channels K1–K4

Per channel: `GPIO → 1 kΩ → ULN2803 input (10 kΩ pull-down) → 5 V pilot relay coil
(1N4007 flyback across it) → pilot NO contact in series with the contactor's A1 coil
terminal; A2 to neutral.`

* Standard channel assignment: **K1 geyser, K2 pump, K3 AC circuit, K4 spare /
  lighting sub-circuit.** Deviations get written on the enclosure label and into the
  device config.
* The contactor switches **live only**; the circuit's neutral runs straight through.
* The load's own MCB stays in circuit and stays upstream of the contactor. Veyviz
  never replaces protection, only switches downstream of it.
* Contactor coil is 230 Vac, taken from the same phase as the module's reference.

### 4.5 The two BL0940 metering channels

Two BL0940s, one UART each — they are single-channel parts with no bus addressing, so
two chips cannot share one RX line.

| | Meter A | Meter B |
|---|---|---|
| UART | UART1 — TX GPIO7, RX GPIO10 | UART0 pins — TX GPIO21, RX GPIO20 |
| Pull-up on MCU RX | **4.7 kΩ to 3V3** | **4.7 kΩ to 3V3** |
| CT position | Around the **load-side incomer live**, after the changeover — total house consumption | Around the **geyser circuit live** (Business install: the AC circuit) |
| Voltage tap | **Load side** (post-changeover) | **Load side** (post-changeover) |
| Entities | `meter_a_voltage/current/power/energy` | `meter_b_voltage/current/power/energy` |

Both meters take voltage from the **load side** on purpose. When the mains fails and
a modified-sine inverter carries the house, `Grid.rms_voltage_valid` is false: the
BL0940's RMS voltage and its active-power figure are not trustworthy on a
chopped waveform, so firmware publishes `UNAVAILABLE` for voltage, power and
energy-rate, and **keeps publishing current**, which is still valid. Silence beats a
wrong number, and a wrong number here becomes a wrong rupee figure on the customer's
bill screen.

### 4.6 Grid-side sense — before the changeover

This is a separate circuit from the meters, and it is what makes "the mains is out
even though your house has light" observable.

* **Voltage magnitude (`grid_voltage`, ADC1 on GPIO1):** grid live → 5 × 470 kΩ in
  series (2.35 MΩ; no single resistor sees more than ~65 V) → 10 kΩ to the mid-rail
  bias → GPIO1. Bias 1.65 V from 2 × 100 kΩ with 10 µF; 10 nF across the bottom leg
  as an anti-alias. Peak at 230 Vrms ≈ ±1.47 V about 1.65 V, inside the ADC's 0–3.1 V
  window at 12 dB attenuation. Firmware samples at 4 kHz for 400 ms (20 cycles) and
  computes true RMS. Expected accuracy **±2 V after calibration (TCB)**.
* **Frequency and fast loss-of-mains (`grid_frequency`, GPIO0):** grid live → 2 ×
  220 kΩ → PC817 LED with an antiparallel 1N4007 → opto output to GPIO0 with a 10 kΩ
  pull-up. 100 pulses/second. Frequency = 1 / (2 × mean interval). **No edge for
  60 ms ⇒ mains gone**, which is roughly 25× faster than waiting for the next
  metering frame.
* `grid_voltage` publishes **0.0 V** during an outage. It is not `UNAVAILABLE`: zero
  volts on the mains side is a true reading, not an unknown one. `UNAVAILABLE` there
  would mean "the sensor failed", which is a different fault with a different fix.

**The changeover neutral question — ask it before you wire.** Most Kerala inverter
changeovers are single-pole: they switch live only, and grid neutral and load neutral
are the same conductor. The grid-side divider then references the shared neutral and
works. **If the changeover is double-pole (switches neutral as well), the grid-side
divider must be referenced to the *grid* neutral, brought in as its own conductor.**
Reference it to the load neutral instead and, during an outage, the divider is
floating and `grid_voltage` returns a stable, plausible, completely fictitious number.
The survey asks whether the changeover is SP or DP for exactly this reason.

### 4.7 CT selection and orientation

* **Use an unburdened current-output CT** — e.g. 100 A : 50 mA split-core
  (SCT-013-000 class). **The burden resistor is on the Veyviz board.** Do not fit a
  voltage-output CT (SCT-013-030 and similar, which have an internal burden): its
  output is already scaled and the reading will be low by a factor you will spend a
  day chasing.
* **Because the burden is on the board, never unplug a CT lead while the conductor is
  carrying current.** An open-secondary current transformer develops a dangerous
  voltage across its terminals. Kill the circuit first, or unclip the CT from the
  conductor before unplugging the jack.
* **The CT goes around exactly ONE conductor — the live.** If it encircles live and
  neutral together the net current is ~0 and the meter reads ~0 W with the geyser
  running. This is the most common metering complaint on this product and it takes
  ten seconds to spot: run a known load and watch `meter_*_current`.
* **Orientation: the arrow (or the `K→L` marking) on the clamp points toward the
  LOAD**, away from the supply. A reversed CT gives negative power. Firmware does not
  silently take the absolute value — losing the sign would also lose the ability to
  see solar export — so a reversed clamp shows up as a negative power figure, which
  is the intended diagnostic.
* Close the clamp until it clicks. A CT that has not fully closed reads low by 10–40 %
  and reads *stably* low, so it looks like a calibration error rather than a
  mechanical one.
* Route CT leads away from the mains conductors inside the DB, and never coil the
  excess around a live cable.
* Verify at commissioning: switch a known load (the geyser, rated on its nameplate),
  compare `meter_b_power` against the nameplate ±10 %, and confirm the sign is
  positive. Full calibration is in `calibration.md`.

---

## 5. Switch module (Living) — 4 channels, 4 wall switches

### 5.1 Mechanical

47 × 46 × 20 mm **(TCB)**. Requires **≥ 25 mm clear depth behind the modular plate**,
after the existing wiring is pushed back. Fits a 3M box only if that box is deep;
budget a 4M or 6M box. The survey measures this per switch board.

### 5.2 The neutral problem

**The module needs a neutral at the switch box.** A very large fraction of older
Kerala switch boards have only the live loop and the switched lives — no neutral. If
neutral is absent, the options in order of preference are:

1. Pull a neutral from the nearest junction box or the DB (needs conduit and a
   chase — quote it).
2. Move the automation for those points to the DB module instead.
3. Decline the point. **Do not "borrow" a neutral from another circuit** and do not
   use the earth as a return, ever.

The survey has a yes/no field for neutral at every switch board. It is the single
biggest driver of install cost surprises.

### 5.3 Relay chain

* **74HC595** (GPIO0 SER, GPIO1 SRCLK, GPIO3 RCLK, GPIO4 OE̅) → **ULN2803** → 8 coil
  lines = 4 relays × (SET, RESET). Channel 4, being monostable, uses SET as a
  continuous hold.
* **74HC165** (GPIO5 PL̅, GPIO1 SRCLK shared, GPIO6 QH) → 8 inputs:
  * inputs 0–3: the four **wall switch** lines,
  * inputs 4–7: the four **relay auxiliary contacts** (contact position sense).
* The aux contacts are what make `RestoreMode.SENSE_ACTUAL` honest. A latching relay's
  contact survives a reboot; the firmware's memory of it does not. At boot the
  firmware *reads the contact* rather than assuming, which is the only correct
  behaviour for a bistable channel.

**Why a shift chain and not I²C:** the wall-switch reflex is the last control path
that survives everything else being dead, so it must not depend on a bus that another
device can hold. The 595/165 chain is a dumb synchronous shift with no addressing and
no arbitration; it cannot be wedged. Firmware polls the 165 every **5 ms**. Worst-case
wall-switch-to-contact latency = 5 ms poll + 40 ms debounce + 25 ms relay pulse ≈
**70 ms; spec is ≤ 100 ms (TCB)**.

### 5.4 Wall switch inputs

* Each wall switch is a **dry contact to GND**. The 165 input has a 10 kΩ pull-up to
  3V3, a 1 kΩ series resistor, and a 100 nF to GND. No mains reaches the 165 input;
  the wall switch must be re-wired as a signal contact, not left in the live loop.
* **Wall switch inputs must never be on GPIO2, GPIO8 or GPIO9.** A wall switch that
  happens to be closed at power-on would hold a strapping pin low and the node would
  not boot. Putting them behind the 165 removes the possibility entirely — which is
  the second reason the shift chain exists.
* **Both edges toggle.** Ordinary Indian wall switches are latching rockers; the
  moment anyone uses the app, the rocker's physical position no longer matches the
  load, so "up means on" is already false. Edge-triggered toggling is the only
  behaviour that stays sane. Tell the customer this at handover.
* **Triple flip within 3 seconds raises a 2-hour manual hold** on that channel
  (`hold1..hold4`). It is the customer's override: automation stops touching that
  channel. It is also the cause of half the "the app won't turn my light off"
  tickets — see `runbook.md` §2.
* Two-way (staircase) switching: replace the two-way pair with a single dry contact
  into the module and drive the load from the module. Do not leave a traveller pair
  in circuit — the module will be back-fed.
* Fan regulators: an electronic/triac regulator in series with a Veyviz channel is
  supported (the channel switches, the regulator dims). A **step-type resistive
  regulator is not** — it dissipates heat behind the same plate as the module.
  Record the regulator type on the survey.

### 5.5 Metering

One BL0940, UART1 (TX GPIO7, RX GPIO10, **4.7 kΩ pull-up on GPIO10**), sensing the
module's own supply voltage and the summed current of the four channels through an
on-board shunt or a small internal CT **(TCB: shunt vs CT decided on the first bench
unit; a shunt is smaller and a CT keeps the sense side off the mains reference)**.
Entities `meter_voltage / meter_current / meter_power / meter_energy`.

---

## 6. Presence node (Living)

Low-voltage node, 5 V USB or a small in-wall SMPS. No mains switching.

| Function | Pin | Wiring |
|---|---|---|
| mmWave (LD2410C) | UART1: RX **GPIO4** ← module TX, TX **GPIO5** → module RX | 3V3 + GND, 256000 baud 8N1. Keep the leads under 150 mm. |
| PIR (AM312 / HC-SR501 3V3) | **GPIO10** | OUT direct, 10 kΩ pull-down. |
| Lux (BH1750, addr 0x23) | I²C **GPIO6 SDA / GPIO7 SCL** | 4.7 kΩ pull-ups on both lines. |
| Temp + RH (SHT30, addr 0x44) | same I²C bus | — |
| IR transmit | **GPIO3** | GPIO → 1 kΩ → 2N3904 base; LED (940 nm) from 5 V through 22 Ω to collector. ~100 mA pulses, RMT-driven. |
| IR receive (TSOP38238) | **GPIO1** | Active-low output, 10 kΩ pull-up, **100 Ω + 4.7 µF RC on its supply** — the receiver is noisy-supply sensitive and will produce phantom decodes without it. Feeds `ir_last_received`. |
| Spare | GPIO0 | Reserved for an external reed switch (door/window) on Guardian installs. |

### 6.1 Mounting — this decides whether the product works

* **Wall mount at 1.2–1.5 m**, boresight across the room, is the reference geometry
  and the one the gate/threshold numbers in `calibration.md` assume.
* **Ceiling mount changes the geometry completely.** Pointing down, the floor sits at
  gate 1–2 and a seated person is a much smaller radial target. If you ceiling-mount,
  you re-do the gate table from scratch.
* **Never aim the radar at a ceiling fan's blade path, an AC's air discharge, a
  curtain in a draught, or an aquarium.** Moving air moves curtains, and a radar
  cannot tell a curtain from a chest.
* **Never aim it at a thin partition wall.** mmWave passes through drywall, plywood
  and thin block. `bed1`/`bed2` in the reference house are separated by a THIN
  partition, and if the node's configured range reaches past that partition it will
  hold presence for the neighbouring room's occupant. That is a reproducible wiring
  and configuration fault, not bad luck. Aim at masonry, or shorten the range so the
  partition is out of reach. Procedure and acceptance numbers in `calibration.md` §2.
* Mark the chosen aim direction on the back-box with a pencil arrow before you plaster
  or paint. The next engineer will need it.

---

## 7. Utility node (Assure) — tank and pump

| Function | Pin | Wiring |
|---|---|---|
| Ultrasonic TRIG (JSN-SR04T) | **GPIO3** | Through a MOSFET level shifter to 5 V. A bare 3.3 V trigger works on most JSN-SR04T v2.0 boards but is marginal against the ~2.5 V threshold and drifts with temperature. Fit the shifter. |
| Ultrasonic ECHO | **GPIO4** | **Divide it: 10 kΩ / 20 kΩ, 5 V → 3.33 V.** An undivided 5 V ECHO into a GPIO is the single most common way to kill this node. |
| Pump contactor drive | **GPIO5** | GPIO → 1 kΩ → ULN2803 (10 kΩ pull-down) → 5 V pilot relay → contactor A1. **Never wire the pump motor through a Veyviz relay.** A 1 HP pump is ~5 A running and ~25 A starting. |
| Contactor aux (NO) | **GPIO6** | Dry contact to GND, 10 kΩ pull-up. This is `pump_running` — the *truth*, as opposed to `pump`, which is the commanded intent. They disagree during a lockout, and that disagreement is the diagnostic. |
| Tank high float | **GPIO7** | NC float switch to GND, 10 kΩ pull-up. Hardware overflow backstop, independent of the ultrasonic. |
| Source low probe / sump float | **GPIO10** | Dry contact to GND, 10 kΩ pull-up. Feeds the dry-run interlock. |
| Pressure transducer (optional) | GPIO1 (ADC1) | 0–3.3 V output types only. |

### 7.1 Ultrasonic mounting

* Mount the JSN-SR04T transducer in the tank lid, **facing straight down**, on the
  centreline, with its face **≥ 20 cm above the maximum water level** — the sensor's
  blind zone is the first 20 cm and readings below it are meaningless. Firmware
  publishes `UNAVAILABLE` below 20 cm and above 400 cm rather than a guess.
* Record `height_cm` (tank internal height) and `sensor_offset_cm` (transducer face to
  max level) on the survey; the level calculation is built from them.
* Seal the cable entry. Kerala tank lids condense heavily; water tracking down the
  cable into the transducer is the usual cause of a sensor that reads 400 cm forever.
* Do not mount over the inlet stream — the falling water gives a distance of about
  15 cm, permanently.
* Keep the cable run under 5 m and away from the pump's motor cable.

### 7.2 Pump wiring

* The starter (DOL or capacitor) stays. Veyviz drives the contactor that feeds the
  starter, or the starter's own coil circuit — **it never replaces overload
  protection**.
* Existing mechanical float switches stay in circuit, in series, as a backstop. If a
  customer has an "automatic pump controller" already, either leave it in series or
  remove it deliberately and record the decision — two controllers fighting over one
  pump is a support call that arrives at 6 a.m.
* Three-phase pump: Veyviz switches the three-phase contactor's coil only. The coil
  circuit is single-phase and must be on the same phase as the node's supply.

---

## 8. Gate node (Gate)

| Function | Pin | Wiring |
|---|---|---|
| Wiegand D0 / D1 | **GPIO0 / GPIO1** | Reader outputs are 5 V open-collector idling high. **Do not pull these up to 5 V.** 1 kΩ series + 10 kΩ pull-up to **3V3**, or a proper level shifter. Reader power comes from its own 12 V supply, ground bonded to the node. |
| Barrier OPEN | **GPIO3** | Relay **dry contact** into the barrier controller's OPEN input. Pulsed, 500 ms. |
| Barrier CLOSE | **GPIO4** | Relay dry contact into the CLOSE input. Pulsed, 500 ms. |
| Loop detector | **GPIO5** | Detector's relay/open-collector output to GND, 10 kΩ pull-up. |
| Photocell (safety beam) | **GPIO6** | **Wire the NC (normally closed) contact.** A cut cable, a lost supply, or a failed beam then reads as *blocked*, and the barrier refuses to close. Wire it NO and the same faults read as *clear*, and the barrier closes on whatever is under it. This is not a preference. |
| Limit: fully open | **GPIO7** | Dry contact to GND, 10 kΩ pull-up. |
| Limit: fully closed | **GPIO10** | Dry contact to GND, 10 kΩ pull-up. |

* **Veyviz never drives the barrier motor.** It presents dry contacts to the existing
  barrier controller, exactly as a wall button would. The controller keeps its own
  limits, its own obstruction logic and its own safety certification.
* The two limit inputs plus the travel timer produce `barrier_state`
  (`closed`/`opening`/`open`/`closing`); default travel time 6 s.
* The node **does not decide whether a tag is authorised**. It publishes the UID and
  the hub decides. A gate node that made that decision locally would need the
  resident database on the pillar.
* Surge: a gate pillar is the most lightning-exposed point on most Kerala sites. Fit
  gas-discharge protection on the loop-detector and Wiegand lines and a dedicated
  earth rod at the pillar. Bond it to the site earth, do not leave it isolated.

---

## 9. Terminal labelling and cable

* Every mains terminal is labelled on the enclosure with a printed label, not a
  marker pen: `L IN`, `N`, `K1 OUT (GEYSER)`, `CT-A`, `CT-B`, `GRID SENSE L`.
* CT leads: shielded twisted pair, shield to board GND at the module end **only**.
* Wall-switch signal cable: 0.5 mm² twisted pair, run in a separate conduit from
  mains wherever possible. Never in the same conduit as a pump motor cable.
* Torque every DB terminal to the DB manufacturer's figure and re-check after 30 days.
  A loose neutral gives a wandering voltage reading that looks exactly like a
  calibration fault.
* Write the device name (`db_main`, `switch_living`, `presence_bed1`) on the
  enclosure and on the DB schedule. The customer's next electrician is not from
  Veyviz.

---

## 10. Bench checklist before the enclosure closes

Every board, every time. Tick each line on the job sheet.

1. GPIO8 pull-up fitted and measures 10 kΩ ±5 % to 3V3, board unpowered.
2. GPIO2 pull-up fitted; continuity from GPIO2 to anything else = **fail**.
3. 4.7 kΩ pull-up present on every BL0940 MCU-RX line. Scope the line: it idles high.
4. Every relay/contactor driver input measures a pull-down to GND with the board
   unpowered.
5. Apply supply with all loads disconnected: **no relay clicks during the first
   second.** A click at power-up means a missing pull-down or a mis-wired OE̅.
6. Node boots (status LED goes solid) and associates. Node enters download mode with
   the BOOT button held. Both, or the board does not ship.
7. Hold BOOT for 5 s: factory reset runs, the node opens its AP. Then re-provision.
8. Relay channel type matches the label and the device config; a heating load on a
   latching channel is refused by firmware at boot — if the node boots with a geyser
   configured on channels 1–3 of a switch module, something has been worked around
   and must be reported, not patched.
9. CT arrows point toward the load; both clamps clicked shut; leads not coiled around
   live conductors.
10. Photograph the finished DB with the cover off and the labels visible, and attach
    it to the job record. `install-survey.md` §15 explains why.
