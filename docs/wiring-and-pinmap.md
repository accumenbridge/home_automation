# Veyviz — Wiring and Pin Map

**Audience:** the electrician doing the installation, and the hardware engineer who
has to sign the board off. Everything here is a constraint, not a preference.
Where a number depends on hardware that has not reached the bench yet it is
marked **(TCB)** — *to confirm on first bench unit*.

**Applies to:** all Veyviz nodes — ESP32-C3-MINI-1 (PCB antenna) or
ESP32-C3-MINI-1U (u.FL, external antenna), 4 MB flash, no PSRAM, ESPHome
**2026.6.5**, Veyviz firmware 0.1.0.

**Status of this revision.** This document was rewritten against the firmware that
actually exists in `firmware/packages/` and `firmware/devices/`, not against the
original design brief. Three things in the previous version were wrong in ways that
would have been built:

* the switch module was described as driving relay coils and wall switches from
  direct GPIO with an auxiliary contact per channel. It does not. It drives eight
  coil lines through a **74HC595** and reads eight inputs through a **74HC165**, and
  **there are no auxiliary contacts — do not wire any** (§3.3, §5.3);
* channel 4 of the switch module was described as a monostable fail-open channel.
  **All four channels are latching.** Nothing on a switch module may carry a geyser,
  pump, motor, AC or an uncontrolled socket (§3.2);
* GPIO20/21 was described as a console the DB module alone gives up. **Every** node
  gives it up — `base.yaml` moves the logger to USB CDC for all of them (§1.1).

Every pin table below is derived from the YAML that validates. Where the firmware and
this document disagree, the firmware is right and this document is a bug.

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

Fifteen pins, of which **eight are freely usable** (0, 1, 3, 4, 5, 6, 7, 10), two are
strapping pins already spent (8 = status LED, 9 = BOOT button), one is refused
outright (2), two are USB (18, 19), and two are UART0 (20, 21) which every device
type reclaims by moving its log console to USB CDC.

The working budget is therefore **eight pins, plus two more if the node is willing to
lose its serial test-pads.** That is why there are shift registers on the switch
module, and it is the number every device type below is measured against.

### 1.1 The unavailable and reserved pins

| Pin(s) | Status | Why |
|---|---|---|
| **GPIO11–GPIO17** | **Do not exist on this module** | GPIO12–17 are bonded inside the package to the embedded 4 MB SPI flash (SPIHD / SPIWP / SPICS0 / SPICLK / SPID / SPIQ) and ESPHome **rejects** them. **GPIO11 is VDD_SPI, the flash supply rail, and ESPHome *silently accepts* `pin: GPIO11`** — it compiles, it passes CI, and it fails only when a board is in front of you. It is on the project blacklist for that reason alone. No Veyviz package references it. |
| **GPIO2** | **Unavailable — do not use** | Strapping pin, sampled at reset. Any external circuit that can hold it low at reset — a relay driver with a pull-down, a wall switch closed to GND, a sensor that idles low — produces a node that never boots, and only in one switch position, so it is diagnosed as intermittent. We refuse it entirely: GPIO2 gets a 10 kΩ pull-up to 3V3 and **no other connection**, on every board. |
| **GPIO8** | **Status LED, driven ACTIVE HIGH. No external pull.** | Strapping pin. The LED anode goes to GPIO8 through 1 kΩ and the cathode to GND, so the pin is **driven high to light the LED and idles low**. See the correction in §1.1.1: the previous revision called for an active-LOW LED plus a mandatory 10 kΩ pull-up, and both are now wrong. `base.yaml` sets `status_led: pin: {number: GPIO8, inverted: false}` and `esphome config` emits the expected "GPIO8 is a strapping PIN" warning on every device — that warning is acknowledged, not a defect. |
| **GPIO9** | **BOOT / factory-reset button, with a 10 kΩ pull-DOWN** | GPIO9 is the pin that actually selects boot mode, and it has a ~45 kΩ internal pull-up, so unconnected = normal boot. The **10 kΩ resistor belongs here, to GND, in series with nothing** — it is the pull-down half of the BOOT button network Espressif specifies. Button from GPIO9 to GND, 100 nF across it. Nothing else is ever wired to GPIO9. |
| **GPIO18 / GPIO19** | Reserved: USB D− / D+ | USB-Serial-JTAG. Factory programming, **the log console on every node** (see below), and the only recovery path on a sealed in-wall unit that has lost its firmware. Leave them on the programming pads and nowhere else. |
| **GPIO20 / GPIO21** | **UART0 — given up deliberately, on every device type** | `base.yaml` sets `logger: hardware_uart: USB_SERIAL_JTAG` for all nodes, which frees UART0 and gives the chip **two** usable hardware UARTs. The DB module spends GPIO20/21 on its second BL0940, the switch module spends them on its only BL0940, and the gate node spends them on SPI. There is **no serial console on any Veyviz terminal block.** Diagnostics go over the native API, or over USB with the board isolated. |

#### 1.1.1 Corrections to the original pin map

Four claims in the original brief and the previous revision of this document did not
survive checking against ESP-IDF, esptool, and the installed ESPHome sources. They are
recorded rather than quietly deleted, because half the boards on a bench are built
from the older sheet. Traced evidence is in `docs/esphome-fidelity.md` §9.

| Previously said | Actually | Consequence if believed |
|---|---|---|
| "GPIO8 status LED, **10 kΩ pull-up mandatory** (strapping pin)", LED wired active-LOW | GPIO8 gates **download-mode entry only**; a normal boot ignores it. Boot mode is chosen by **GPIO9**. An active-LOW LED sits with its driver holding the strap **low through reset**, which is the one thing that must not happen — and combined with GPIO9 low it is an *undefined* strapping combination, not merely a wrong one. **The LED is active HIGH and GPIO8 carries no external resistor to 3V3.** | A board that is awkward or impossible to put into download mode, and an intermittent boot failure nobody can reproduce because it depends on what the LED was doing at reset. |
| The 10 kΩ strapping resistor belongs on GPIO8, to 3V3 | The 10 kΩ in Espressif's reference is a **pull-DOWN on GPIO9**, because GPIO9 has a ~45 kΩ internal pull-up and a BOOT button needs a defined low. | Nobody fits the resistor the BOOT button actually wants, and the pin that got one did not need it. |
| "GPIO 11–17 are internal flash" | True of 12–17, which ESPHome rejects. **GPIO11 is VDD_SPI and ESPHome accepts it silently.** | A config that builds cleanly, passes CI, and fails only on hardware. It is the worst failure shape we have. |
| GPIO20/21 assigned to a BL0940 without comment; console described as lost on the DB module only | GPIO20/21 **is UART0, the log console, on every device type**, and every device type gives it up in `base.yaml`. | A device that compiles, runs, and has no diagnostics on the one interface an installer reaches for first — on nodes where nobody expected that. |

### 1.2 Analog

* **ADC1 = GPIO0, GPIO1, GPIO2, GPIO3, GPIO4.** Usable with the radio on.
* **ADC2 = GPIO5.** **Unusable while WiFi is active.** Every Veyviz node keeps the
  radio up permanently, so ADC2 does not exist for us. GPIO5 carries a digital
  function on every device type — never a sensor.
* Net: an analog input must be on **GPIO0, GPIO1, GPIO3 or GPIO4** (GPIO2 being
  excluded by §1.1). There are exactly four analog-capable pins on this product, and
  only the DB module uses one (`grid_voltage`, GPIO1).
* GPIO0/GPIO1 are the optional 32 kHz crystal pads (XTAL_32K_P/N). No Veyviz board
  fits that crystal, so both are free for general use.

### 1.3 Mandatory external components (all boards)

| Where | Component | Reason for it |
|---|---|---|
| GPIO2 → 3V3 | 10 kΩ, 1 % | Strapping, pin otherwise unconnected. |
| **GPIO9 → GND** | **10 kΩ, 1 %**, plus button to GND and 100 nF | The BOOT/factory-reset network. This is the strapping resistor that matters. |
| GPIO8 → LED | 1 kΩ series, **LED cathode to GND** | Active-HIGH status LED. **No pull-up to 3V3 on this pin.** |
| **BL0940 TX → MCU RX line** | **4.7 kΩ pull-up to 3V3** | **The BL0940's UART TX pin is open-drain.** With no pull-up the line floats: you get either nothing at all or intermittent frames whose checksum fails, which the firmware correctly reports as `UNAVAILABLE` metering. It is the number-one cause of "the energy readings come and go". **Mandatory, 4.7 kΩ, placed within 10 mm of the BL0940.** |
| Every relay/contactor driver input | 10 kΩ pull-**down** to GND | During reset and during the ~200 ms before firmware runs, every ESP32 GPIO is a high-Z input. Without the pull-down the driver input floats and a coil can pick up. The pull-down is what makes "fail-open" true *in hardware*, before any code exists. |
| **74HC595 outputs → ULN2803 inputs** | 10 kΩ pull-**down** each, at the ULN input | Same argument one stage further out: the 595's storage register contents are undefined between power-on and the first latched write. See §3.4 and the open item in §5.3.1 — this is the pull-down that keeps a latching relay from taking a spurious pulse at power-up. |
| **Gate node, GPIO7 (RFID CS) → 3V3** | **10 kΩ, mandatory** | GPIO21 carries SPI CLK on that node and is also ROM UART0 TX; the bootloader drives it for ~200 ms after every reset. The pull-up on CS is what keeps the reader deselected through that, and it is the only thing that does. |
| ESP32 3V3 rail | 470 µF bulk at the SMPS + 100 µF + 100 nF within 10 mm of the module | A WiFi TX burst coincident with a relay coil pulse is a ~500 mA step. Undersized bulk shows up as random reboots that correlate with switching — see `runbook.md` §1. |
| I²C SDA / SCL (presence node) | 4.7 kΩ each to 3V3 | Bus runs at 100 kHz (`presence.yaml`). Distinct from the BL0940 pull-up; both happen to be 4.7 kΩ. |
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

## 2. Pin allocation, all device types — as built

One table so that a firmware change on one device type cannot silently break another.
`—` means unused on that device; unused pins are left unconnected except GPIO2, which
always carries its pull-up. Every row here was read out of the validated config, not
out of a schematic.

| GPIO | db_module | switch4 | presence | utility | gate |
|---|---|---|---|---|---|
| 0 | Zero-cross opto in (grid side) | **spare** | **spare** (ext. reed on Guardian) | **spare** | Limit switch: fully open |
| 1 | Grid voltage divider → ADC1 | **spare** | IR receiver (TSOP38238) | **spare** | SPI MISO (RFID) |
| 2 | **NC, 10k pull-up** | **NC, 10k pull-up** | **NC, 10k pull-up** | **NC, 10k pull-up** | **NC, 10k pull-up** |
| 3 | Contactor K1 drive | 595 **SER** (data) | IR transmit LED | Ultrasonic TRIG | Barrier OPEN relay |
| 4 | Contactor K2 drive | 595 **SRCLK** (clock) | LD2410 UART1 **RX** (← module TX) | Ultrasonic ECHO (divided) | Barrier CLOSE relay |
| 5 | Contactor K3 drive | 595 **RCLK** (latch) | LD2410 UART1 **TX** (→ module RX) | Pump contactor drive | Loop detector in |
| 6 | Contactor K4 drive | 165 **QH** (serial in) | I²C SDA | Contactor aux contact in | Photocell in (**NC loop**) |
| 7 | BL0940-A UART1 TX | 165 **CLK** | I²C SCL | Sump float in | RFID **CS** (**10k pull-up, mandatory**) |
| 8 | **Status LED, active HIGH** | **Status LED, active HIGH** | **Status LED, active HIGH** | **Status LED, active HIGH** | **Status LED, active HIGH** |
| 9 | **BOOT / factory reset, 10k pull-DOWN** | same | same | same | same |
| 10 | BL0940-A UART1 RX **(4k7)** | 165 **PL̅** (load) | PIR OUT | **spare** | Limit switch: fully closed |
| 18 | USB D− | USB D− | USB D− | USB D− | USB D− |
| 19 | USB D+ | USB D+ | USB D+ | USB D+ | USB D+ |
| 20 | BL0940-B UART0 RX **(4k7)** | **BL0940 UART0 RX (4k7)** | (console pad, unused) | (console pad, unused) | SPI MOSI (RFID) |
| 21 | BL0940-B UART0 TX | **BL0940 UART0 TX** | (console pad, unused) | (console pad, unused) | SPI CLK (RFID) |

Pin count against the eight free pins: db_module 8/8 plus both UART0 pins; switch4
6/8 plus both UART0 pins; presence 6/8; utility 5/8; gate 8/8 plus both UART0 pins.

**Two changes here will surprise anyone working from the old sheet.**

1. **The switch module's BL0940 is on GPIO20/21, not GPIO7/GPIO10.** `switch4.yaml`
   includes `metering.yaml` and does not override its pins, and `metering.yaml`
   defaults to `rx_pin: GPIO20 / tx_pin: GPIO21`. GPIO7 and GPIO10 on that board are
   the 74HC165's clock and load lines. **The 4.7 kΩ pull-up belongs on GPIO20** on a
   switch module.
2. **The 595 and the 165 do not share a clock.** The old sheet had both on GPIO1.
   ESPHome's `sn74hc595` and `sn74hc165` components each own their clock pin and
   clock independently, so they get one each: GPIO4 for the 595, GPIO7 for the 165.
   Six pins for the pair, not five.

---

## 3. Relay type: which channels MUST be fail-open

### 3.1 The rule

* A **latching (bistable) relay holds its contact position with no coil current.**
  It survives a power cut in whatever state it was left in. On a light that is
  correct and desirable: the outage ends, the light is back the way the customer
  left it. It also costs nothing to hold — eight ordinary coil relays across a house
  burn ~12.8 W continuously, which is about 94 hours of a 1200 Wh inverter battery
  spent on nothing but holding contacts, and 1.6 W of it is dissipated inside a
  sealed wall back-box with nowhere to go.
* The identical behaviour on a **3 kW geyser is a hazard.** Power fails at 22:00
  with the geyser on. The family is asleep or the house is empty. Power returns at
  03:00 and a 3 kW element re-energises with nobody in the building — and, after a
  water cut, quite possibly in a dry tank. Nothing decided to do that. No code ran.
  The contact was simply still closed.
* Therefore: **any load that turns electricity into heat, or that must not start
  unattended, is wired to a monostable (non-latching, coil-held) relay or
  contactor, and its firmware channel is `restore_mode: ALWAYS_OFF`.** When the
  supply goes, the coil drops out and the contact opens. There is no software in
  that path.

### 3.2 Applied to the hardware as built

| Device | Channel | Firmware | Relay fitted | Permitted loads |
|---|---|---|---|---|
| **db_module** | K1–K4 | `switch: platform: gpio`, `restore_mode: ALWAYS_OFF` | **Coil-held DIN contactor, always.** There is no latching option on this product. | Geyser, pump, AC circuit, motor, any sub-circuit. All four are fail-open by construction. |
| **switch4** | 1, 2, 3, **4** | `switch: platform: template`, `restore_mode: RESTORE_DEFAULT_OFF`, coil pulsed via the 595 | Bistable latching, 2-coil, 5 V, 16 A 250 Vac contact | **Lights, fans, pooja lamp, TV points. Nothing else.** |
| **utility** | Pump | `output: platform: gpio` driven only by the interlock script; the `pump` switch is `ALWAYS_OFF` | Pilot relay → coil-held contactor | Pump only. |
| **gate** | OPEN / CLOSE | `switch: platform: template`, `restore_mode: ALWAYS_OFF`, pulsed 500 ms | Monostable, **dry contact only** | Barrier controller input terminals. Never the barrier motor. |

**All four switch-module channels are latching.** The previous revision reserved
channel 4 as a monostable fail-open channel; the firmware does not implement that and
the board is not populated for it. `switch4.yaml` gives every channel the same
SET/RESET pulse pair off the 595, and there is no channel on a switch module that may
legally carry a geyser, pump, motor, AC point, or a socket whose future load you
cannot control.

**What goes wrong if you ignore this.** Put a geyser on a switch-module channel and
nothing complains: `esphome config` passes, the light-bulb icon is cosmetic, the
channel switches 16 A perfectly well, and the install works for months. The failure
arrives on the first long outage — the contact is still closed, the element
re-energises unattended when the mains returns, and the only fault report is a burst
geyser or a burned-out element. **There is no firmware check.** The
`RelayChannel.validate()` / `UnsafeChannelConfig` refusal described in the older
sheet lives in the **simulator**, not on the chip; the ESP32 has no concept of load
kind. This rule is enforced by the install survey and by the person holding the
screwdriver, and by nothing else.

**Loads that must be fail-open go to the DB module.** That is the whole reason the DB
module has four contactor channels: K1 geyser, K2 pump, K3 AC circuit, K4 spare. If a
switch board has a geyser point on it, the automation for that point moves to the DB,
or the point is declined. Record the decision on the survey.

**The socket trap.** A general-purpose socket is not a heating load until somebody
plugs an immersion rod, an iron, or a room heater into it — which, in a bathroom or a
kitchen, they eventually will. **Any socket circuit whose future load you cannot
control goes on a DB contactor channel, not on a switch module.**

**Consequence of the fail-open channels, and it is a real one:** across a *warm*
reset — an OTA update, a watchdog reset, the restart button — the driver pads return
to their reset default (input, no drive) for a few hundred milliseconds, so every
coil-held channel genuinely opens and re-closes. That is the correct and intended
behaviour; it is what "fail-open" means. Its side effect is that a fridge or an AC
downstream of a coil-held channel can be pushed into its compressor restart lockout
(~3 minutes) by a firmware update. Schedule OTA windows accordingly, and see
`runbook.md` §0.3. The latching channels on a switch module do **not** do this — they
are not driven at reset, and the boot re-pulse in §3.3 puts them back where they were
without the contact having moved.

### 3.3 A latching relay does not get a feedback contact. Do not wire one.

**This retires a hardware requirement the previous revision and
`docs/esphome-fidelity.md` both called for.** That analysis concluded that
`SENSE_ACTUAL` restore needs an auxiliary contact per latching channel wired back to a
GPIO, and priced it at +1 GPIO and +1 isolation path per channel. **The firmware does
not do that, the board does not carry it, and it is not needed.** If you are holding a
board revision with aux-contact terminals on it, leave them unpopulated and unwired.

The argument, in the order it has to be made:

1. **A latching relay only moves when its coil is pulsed, and only this chip pulses
   it.** There is no other actor. The contact therefore cannot change while the chip
   is off. **The state saved in flash *is* the contact position** — not a belief about
   it, a record of the last thing that moved it.
2. That leaves exactly **one** gap: power lost in the window between saving the state
   and pulsing the coil. Two mechanisms close it, and both are in `switch4.yaml`:
   * **Write-ahead.** `switch.template.publish` comes **before** the coil pulse in
     every action. Lose power in between and flash holds what the customer asked for
     while the contact still holds the old position — a divergence the next step
     repairs. Pulse first and publish second and you get the opposite: flash holds the
     *old* state and boot silently undoes the command.
   * **Boot re-pulse.** `restore_mode: RESTORE_DEFAULT_OFF` makes
     `TemplateSwitch::setup()` call `turn_on()`/`turn_off()` on the restored state,
     which runs those same actions and re-pulses the coil to the remembered position.
     **Pulsing a latching relay to where it already is does nothing**, so it is
     idempotent — and unlike sensing, it *corrects* a divergence instead of merely
     reporting one.
3. So the firmware **asserts** the contact position at boot rather than reading it. An
   aux contact would tell you about a disagreement; the re-pulse removes the
   disagreement. Sensing is strictly the weaker of the two.

A footgun that has already cost one debugging session, recorded here because the
electrician's bench is where it shows up as "the lights don't come back after a power
cut": the boot re-pulse fires from the **`turn_on_action` / `turn_off_action`**. The
separate **`on_turn_on:` trigger does NOT fire on restore.** Moving the pulse there
fails silently — the config still validates, the switch still works from the app, and
only a power cut reveals it.

### 3.4 Bistable relay drive — the 595 chain

Two coils per relay: SET and RESET. All eight lines come off one 74HC595 through a
ULN2803.

* 595 bit map, as wired in `switch4.yaml`:
  `Q0` relay1 SET, `Q1` relay1 RESET, `Q2` relay2 SET, `Q3` relay2 RESET,
  `Q4` relay3 SET, `Q5` relay3 RESET, `Q6` relay4 SET, `Q7` relay4 RESET.
* Pulse width **30 ms** (`relay_pulse` in `switch4.yaml`), datasheet minimum plus
  margin. **Never a continuous drive** — the coil is rated for pulses and will burn.
  **(TCB: confirm against the chosen part's datasheet on the first bench unit and
  trim if the relay is faster.)**
* SET and RESET of the same relay are never asserted together. The firmware turns one
  output on, delays, and turns it off; nothing in the action set asserts both.
* Each ULN2803 input carries its own **10 kΩ pull-down to GND**. This is the component
  that makes the design safe, and §5.3.1 explains why it is carrying more weight here
  than it did in the original design.
* **(TCB: confirm the bistable part's 25–30 ms pulse energy against the 5 V rail with
  two channels pulsed inside one ESPHome loop iteration.)**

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
* The entities are named `Relay1`..`Relay4` and stay that way on every install —
  ESPHome derives the wire identity from the entity name, so renaming a channel here
  would move the entity and break the hub's rules. What K2 is wired to belongs on the
  enclosure label and the survey, not in the firmware.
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
a modified-sine inverter carries the house, the BL0940's RMS voltage and its
active-power figure are not trustworthy on a chopped waveform. The chip cannot tell —
it integrates assuming a sinusoid — so the *hub* discards those values, using the
grid-side sense below to know when to. Current stays valid throughout.

Both chips run `legacy_mode: false` with the board's own shunt and divider values;
`docs/calibration.md` §1.0 explains what that key does and why leaving it at its
default would put a factor-of-two error onto a customer's bill.

### 4.6 Grid-side sense — before the changeover

This is a separate circuit from the meters, and it is what makes "the mains is out
even though your house has light" observable.

* **Voltage magnitude (`grid_voltage`, ADC1 on GPIO1):** grid live → 5 × 470 kΩ in
  series (2.35 MΩ; no single resistor sees more than ~65 V) → 10 kΩ to the mid-rail
  bias → GPIO1. Bias 1.65 V from 2 × 100 kΩ with 10 µF; 10 nF across the bottom leg
  as an anti-alias. Peak at 230 Vrms ≈ ±1.47 V about 1.65 V, inside the ADC's 0–3.1 V
  window at 12 dB attenuation. Firmware sweeps the pin for **400 ms (20 mains
  cycles)** through the stock `ct_clamp` component, which returns
  `sqrt(mean(x²) − mean(x)²)` — true RMS of the AC component with the DC bias
  removed. The achieved sample rate is whatever `loop()` manages, **not** a guaranteed
  4 kHz; `ct_clamp` logs it at boot and the bench reads it there. Expected accuracy
  **±2 V after calibration (TCB)**.
* **Frequency and fast loss-of-mains (`grid_frequency`, GPIO0):** grid live → 2 ×
  220 kΩ → PC817 LED with an antiparallel 1N4007 → opto output to GPIO0 with a 10 kΩ
  pull-up. **One pulse per mains cycle, 50/s at 50 Hz** — a single PC817 conducts on
  one polarity only, and the antiparallel diode is there to keep the LED inside its
  6 V reverse rating, not to rectify the other half. A board fitted with back-to-back
  optos gives two pulses per cycle and changes one substitution
  (`grid_zc_pulses_per_cycle`); nothing else moves. **No edge for 60 ms ⇒ mains
  gone**, which is roughly 25× faster than waiting for the next metering frame.
* `grid_voltage` publishes **0.0 V** during an outage. It is not `UNAVAILABLE`: zero
  volts on the mains side is a true reading, not an unknown one. `UNAVAILABLE` there
  would mean "the sensor failed", which is a different fault with a different fix. A
  20 V deadband stops the divider's own noise floor being reported as phantom mains.
* `grid_frequency` goes **UNAVAILABLE**, not 0.0 Hz, when the mains is gone.
  Frequency is a property of a waveform; with no waveform there is no frequency, and
  "0 Hz" is the much stronger and false claim that the mains is present and stopped.
  The firmware uses `pulse_meter` with an explicit timeout for this reason — a
  `pulse_counter` would decay a lost mains over its averaging window instead of
  showing it at the first missing edge.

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

## 5. Switch module (Living, Bedroom) — 4 channels, 4 wall switches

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

### 5.3 The shift-register chain — why it exists

**The arithmetic that forced it.** Four latching relays need **eight** coil lines: a
SET and a RESET per channel, because a bistable relay is moved by pulsing one coil or
the other, not by holding a level. Four wall switches need four more inputs. Twelve
signals, against **eight** unencumbered GPIOs on an ESP32-C3-MINI-1. It does not fit,
and no amount of pin-shuffling makes it fit — GPIO2, 8 and 9 are spoken for and 11–17
do not exist.

* **74HC595** — GPIO3 SER (data), GPIO4 SRCLK (clock), GPIO5 RCLK (latch) → ULN2803 →
  **8 coil lines** = 4 relays × (SET, RESET).
* **74HC165** — GPIO10 PL̅ (load), GPIO7 CLK, GPIO6 QH (serial out → ESP in) →
  **8 inputs**: 0–3 are the four wall switches, 4–7 are spare and unpopulated.

**Six pins buy sixteen I/O. Twelve pins would have bought twelve, and there are only
eight.** That is the entire justification, and it leaves GPIO0 and GPIO1 free on this
board.

**Why a shift chain and not I²C.** The wall-switch reflex is the last control path
that survives everything else being dead, so it must not depend on a bus that another
device can hold. The 595/165 chain is a dumb synchronous shift with no addressing and
no arbitration; it cannot be wedged, and there is no second master to wedge it. The
165 is read **in `loop()`** — `SN74HC165Component::loop()` calls `read_gpio_()` on
every iteration, there is no poll interval to configure and none to get wrong — so
the wall switch keeps sub-frame latency. Worst case wall-switch-to-contact ≈ one loop
iteration + 40 ms debounce + 30 ms relay pulse ≈ **75 ms; spec is ≤ 100 ms (TCB on the
bench, since the loop period is what it is and not what we specify).**

**The second reason the chain exists:** it puts every wall switch behind a shift
register, so no wall switch is on a GPIO at all. A wall switch that happened to be
closed at power-on could otherwise hold a strapping pin low and the node would not
boot — a "dead" device that is only dead in one rocker position, which is the worst
kind of intermittent fault to be handed.

#### 5.3.1 Open hardware item: the 595's output-enable

**(TCB, and it must be closed before the first production board.)**

`switch4.yaml` configures the 595 with three pins only and does **not** declare an
`oe_pin`. Read `sn74hc595.cpp`: the component drives OE̅ high (outputs Hi-Z) before
the first write and low again after the zero word is latched **only if `oe_pin` is
configured**. With no `oe_pin`, nothing sequences OE̅, so the board must tie it low
permanently — and a 74HC595's storage register comes up **undefined** at power-on.
Between power-on and `setup()` shifting in zeros, a coil line can therefore be driven
high, and on a *latching* relay a spurious pulse is a contact that stays moved.

Until that is closed, the only thing standing between a cold start and a relay flip is
the **10 kΩ pull-down at each ULN2803 input**, which loses to a 595 output actively
driving high. Fit the pull-downs regardless; they are cheap and they are correct for
every other window. The two candidate fixes, in preference order:

1. **Declare `oe_pin: GPIO0` in `switch4.yaml`** and pull OE̅ high with 10 kΩ on the
   board. GPIO0 and GPIO1 are free on this device type, so this costs one spare pin
   and gets exactly the "shift zeros, latch, then enable" sequence the component
   already implements. **This is the recommended fix; it is a one-line firmware
   change and it is not in this document's scope to make.**
2. Gate the ULN2803's common enable from a hardware power-on-reset, so the driver
   stage cannot conduct for the first ~500 ms regardless of what the 595 holds.

Bench check §10.5 — *no relay clicks in the first second at power-up* — is what
catches this on a real board. It is not optional.

### 5.4 Wall switch inputs

* Each wall switch is a **dry contact to GND** into a 74HC165 input. The input has a
  10 kΩ pull-up to 3V3, a 1 kΩ series resistor, and a 100 nF to GND. No mains reaches
  the 165; the wall switch must be re-wired as a signal contact, not left in the live
  loop.
* **Both edges toggle.** Ordinary Indian wall switches are latching rockers; the
  moment anyone uses the app, the rocker's physical position no longer matches the
  load, so "up means on" is already false. Edge-triggered toggling is the only
  behaviour that stays sane. Tell the customer this at handover.
* **Triple flip within 3 seconds raises a 2-hour manual hold** on that channel
  (`hold1`..`hold4`). It is the customer's override: automation stops touching that
  channel. The wall switch itself ignores the hold — the hand on the switch outranks
  everything. It is also the cause of half the "the app won't turn my light off"
  tickets — see `runbook.md` §2.
* Two-way (staircase) switching: replace the two-way pair with a single dry contact
  into the module and drive the load from the module. Do not leave a traveller pair
  in circuit — the module will be back-fed.
* Fan regulators: an electronic/triac regulator in series with a Veyviz channel is
  supported (the channel switches, the regulator dims). A **step-type resistive
  regulator is not** — it dissipates heat behind the same plate as the module.
  Record the regulator type on the survey.

### 5.5 Metering

One BL0940 on **UART0's pins — TX GPIO21, RX GPIO20, 4.7 kΩ pull-up on GPIO20** —
sensing the module's own supply voltage and the summed current of the four channels
through an on-board shunt or a small internal CT **(TCB: shunt vs CT decided on the
first bench unit; a shunt is smaller and a CT keeps the sense side off the mains
reference)**. Entities `meter_voltage / meter_current / meter_power / meter_energy`.

The switch module has no serial console, for the same reason as every other node.
That is not a hardship on a board sealed behind a wall plate.

---

## 6. Presence node (Living, Bedroom)

Low-voltage node, 5 V USB or a small in-wall SMPS. No mains switching. Six of eight
free pins used; GPIO0 is spare and reserved for an external reed switch (door/window)
on Guardian installs.

| Function | Pin | Wiring |
|---|---|---|
| **LD2410** mmWave | UART1: RX **GPIO4** ← module TX, TX **GPIO5** → module RX | 3V3 + GND, 256000 baud 8N1. Keep the leads under 150 mm. |
| PIR (AM312 / HC-SR501 3V3) | **GPIO10** | OUT direct, 10 kΩ pull-down. |
| Lux (BH1750, addr 0x23) | I²C **GPIO6 SDA / GPIO7 SCL** | 4.7 kΩ pull-ups on both lines; bus at 100 kHz. |
| Temp + RH (SHT30/31, addr 0x44) | same I²C bus | Driven by the `sht3xd` platform. |
| IR transmit | **GPIO3** | GPIO → 1 kΩ → 2N3904 base; LED (940 nm) from 5 V through 22 Ω to collector. ~100 mA pulses, RMT-driven, `non_blocking: true`. |
| IR receive (TSOP38238) | **GPIO1** | Active-low output, 10 kΩ pull-up, **100 Ω + 4.7 µF RC on its supply** — the receiver is noisy-supply sensitive and will produce phantom decodes without it. Feeds `ir_last_received`. |
| Spare | GPIO0 | Reserved for an external reed switch on Guardian installs. |

**The radar is an LD2410, and that is a product decision, not a substitution.** The
LD2410 and the LD2450 do not expose the same quantities and no firmware can paper over
that: the still/moving **energies** exist only on the LD2410, and `target_count`
exists only on the LD2450. The hub's rules are written against the energies — they are
what separates a person sitting still from a curtain in a draught — so the LD2410 is
the shipping part. **If a box of LD2450s arrives, they are not a drop-in.** An LD2450
build is a separate package (`presence_ld2450.yaml`), not a jumper setting.

The node publishes **three** distances (`moving`, `still`, `detection`), not one.
Collapsing them would throw away the single best diagnostic for partition
bleed-through: a neighbour through a thin wall shows as a *still* return at a range
past the partition (§6.1, and `calibration.md` §2.7).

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

Five of eight free pins used. GPIO0, GPIO1 and GPIO10 are spare.

| Function | Pin | Wiring |
|---|---|---|
| Ultrasonic TRIG (JSN-SR04T) | **GPIO3** | Through a MOSFET level shifter to 5 V. A bare 3.3 V trigger works on most JSN-SR04T v2.0 boards but is marginal against the ~2.5 V threshold and drifts with temperature. Fit the shifter. **Leave the module in its default trigger/echo mode — do not strap it for serial.** |
| Ultrasonic ECHO | **GPIO4** | **Divide it: 10 kΩ / 20 kΩ, 5 V → 3.33 V.** An undivided 5 V ECHO into a GPIO is the single most common way to kill this node. |
| Pump contactor drive | **GPIO5** | GPIO → 1 kΩ → ULN2803 (10 kΩ pull-down) → 5 V pilot relay → contactor A1. **Never wire the pump motor through a Veyviz relay.** A 1 HP pump is ~5 A running and ~25 A starting. |
| Contactor aux (NO) | **GPIO6** | Dry contact to GND, 10 kΩ pull-up. This is `pump_running` — the *truth*, as opposed to `pump`, which is the commanded intent. |
| **Sump / source float** | **GPIO7** | Dry contact to GND, 10 kΩ pull-up. **Closed = there is water to lift.** Feeds the dry-run interlock and is published as `sump_float`. |
| Spare | GPIO0, GPIO1, GPIO10 | GPIO1 is ADC1 and remains the pressure-transducer option (0–3.3 V output types only) if one is ever fitted. |

**Changed from the previous revision: there is no tank high-float GPIO.** The old
sheet put a hardware overflow backstop on GPIO7 and the source probe on GPIO10; the
firmware has one float input, the sump float, on GPIO7. **The mechanical tank high
float stays fitted and stays wired in series with the contactor coil circuit** — it is
a hardware backstop that works with the node unplugged, which is the whole point of
it, and routing it through a GPIO would have made it depend on firmware. Bench check
§10.11 proves it with the node's WiFi pulled.

**`pump` accepts the command; the interlock is what refuses.** This reads like a bug
the first time. `pump` carries the commanded intent, `pump_running` carries the
contactor's aux contact, and during a lockout **they disagree** — that disagreement is
the only observable separating "the hub never asked" from "the hub asked and the node
refused". `pump_lockout` says which (`none` / `dry_run` / `overflow`). If the two ever
*agree* during a forced lockout, the aux contact is mis-wired and the entire safety
story is unverifiable.

### 7.1 Ultrasonic mounting

* Mount the JSN-SR04T transducer in the tank lid, **facing straight down**, on the
  centreline, with its face **≥ 20 cm above the maximum water level** — the sensor's
  blind zone is the first 20 cm and readings below it are meaningless. Firmware
  publishes `unavailable` below 20 cm and above 400 cm rather than a guess, and
  `tank_level`, `tank_full` and `tank_empty` go unavailable with it.
* Record `tank_height_cm` (tank internal height) and `sensor_offset_cm` (transducer
  face to max level) on the survey; they are typed into the device file and the level
  calculation is built from them.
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

**The reader is an RC522 on SPI, not a Wiegand reader.** The previous revision spent
two pins on Wiegand D0/D1; the firmware uses `rc522_spi`, which costs four (CLK, MOSI,
MISO, CS). The RC522 was chosen over the PN532 because it is natively 3V3 so nothing
on the bus needs level shifting, it has no mode jumper to be left wrong inside a
pillar nobody will open again, and its `on_tag` hands over a plain UID string instead
of pulling in the whole NDEF stack this node has no use for.

Ten signals against eight free pins, so **GPIO20/21 are spent here too** — the same
trade every other node makes. Losing two console test-pads inside a sealed pillar box
costs diagnostics nobody can reach anyway; losing the two limit switches instead would
cost the node its only means of knowing where the arm actually is.

| Function | Pin | Wiring |
|---|---|---|
| SPI CLK (RC522) | **GPIO21** | Also ROM UART0 TX — the bootloader drives it for ~200 ms after every reset. Harmless **only** because CS carries its pull-up; see below. |
| SPI MOSI (RC522) | **GPIO20** | ROM UART0 RX, an input at boot, so no contention. |
| SPI MISO (RC522) | **GPIO1** | — |
| RFID **CS** | **GPIO7** | **10 kΩ pull-up to 3V3, mandatory, not advisory.** It is what keeps the reader deselected while the ROM bootloader is driving GPIO21. |
| Barrier OPEN | **GPIO3** | Relay **dry contact** into the barrier controller's OPEN input. Pulsed, 500 ms. |
| Barrier CLOSE | **GPIO4** | Relay dry contact into the CLOSE input. Pulsed, 500 ms. |
| Loop detector | **GPIO5** | Detector's relay/open-collector output to GND, 10 kΩ pull-up. |
| Photocell (safety beam) | **GPIO6** | **Wire the NC (normally closed) contact.** See below. |
| Limit: fully open | **GPIO0** | Dry contact to GND, 10 kΩ pull-up. |
| Limit: fully closed | **GPIO10** | Dry contact to GND, 10 kΩ pull-up. |

* **The photocell is wired to its normally-closed contact and this is not a
  preference.** The beam's NC contact holds the pin at GND while the gateway is clear;
  a cut cable, a lost beam supply or a failed emitter lets the pull-up take the pin
  high, which reads as **BLOCKED** and the barrier refuses to close. Wire it NO and
  the same three faults read as *clear*, and the arm closes on whatever is under it.
  The firmware deliberately does **not** invert this input — the safety argument lives
  in the copper and the YAML agrees with it.
* **A beam broken while the arm is coming down aborts the close and drives the arm
  back up**, on the chip, with no network in the path. It is the only reflex on this
  node and it is there because a boom arm is the only load in this product that can
  put steel through a windscreen.
* **Veyviz never drives the barrier motor.** It presents dry contacts to the existing
  barrier controller, exactly as a wall button would. The controller keeps its own
  limits, its own obstruction logic and its own safety certification. Both relays are
  monostable and `ALWAYS_OFF`, so a power cut leaves both inputs released rather than
  latched into a command.
* The two limit inputs plus the commanded direction produce `barrier_state`
  (`closed` / `opening` / `open` / `closing` / **`unknown`**). A made limit outranks
  the direction. **`unknown` is a real, expected state** — a barrier caught mid-travel
  by a power cut comes back with neither limit made, and saying so beats claiming
  "closed" about a gateway with a gap under the arm. The two limit switches are
  **internal to the node** and never reach the hub; their whole content is already in
  `barrier_state`.
* The node **does not decide whether a tag is authorised**. It publishes the UID
  verbatim — no case normalisation, no separator stripping — and the hub decides. A
  whitelist on the pillar keeps admitting a cloned fob while the node is offline, and
  revoking one would mean a site visit per gate. The cost is that with the hub down
  nobody gets in on a tag and the guard lifts the arm by hand: a failure everyone can
  see, rather than one nobody can.
* Surge: a gate pillar is the most lightning-exposed point on most Kerala sites. Fit
  gas-discharge protection on the loop-detector and reader lines and a dedicated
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
* Write the device name (`veyviz-db-main`, `veyviz-sw-living`,
  `veyviz-presence-bed1`) on the enclosure and on the DB schedule. The customer's next
  electrician is not from Veyviz.

---

## 10. Bench checklist before the enclosure closes

Every board, every time. Tick each line on the job sheet.

1. **GPIO8 carries the status LED wired ACTIVE HIGH** (anode to GPIO8 through 1 kΩ,
   cathode to GND) and **no pull-up to 3V3**. A board built to the old sheet has this
   backwards; rework it.
2. **GPIO9 carries a 10 kΩ pull-down to GND**, the BOOT button and its 100 nF. This is
   the strapping resistor that matters.
3. GPIO2 pull-up fitted; continuity from GPIO2 to anything else = **fail**.
4. Nothing on the board connects to GPIO11–GPIO17. **A schematic that references
   GPIO11 passes CI and fails here** — check it by eye, the toolchain will not.
5. 4.7 kΩ pull-up present on every BL0940 MCU-RX line: **GPIO10 and GPIO20** on a DB
   module, **GPIO20** on a switch module. Scope the line: it idles high.
6. Every relay/contactor driver input, and every ULN2803 input fed from a 74HC595,
   measures a pull-down to GND with the board unpowered.
7. Apply supply with all loads disconnected: **no relay clicks during the first
   second.** A click at power-up on a switch module means a missing ULN pull-down or
   the unsequenced 595 OE̅ of §5.3.1 — stop and report it, do not ship past it.
8. Node boots (status LED goes solid) and associates. Node enters download mode with
   the BOOT button held. Both, or the board does not ship.
9. Hold BOOT for 5 s: factory reset runs, the node opens its AP. Then re-provision.
10. **Relay channel type matches the label and the device config.** There is no
    firmware check for this — a geyser on a switch-module channel boots and works.
    A heating load, a motor load, or an uncontrolled socket on a switch module is a
    **fail**, and it is fixed by moving the point to the DB module, not by editing a
    config.
11. Utility node only: lift the tank high float by hand and confirm the contactor
    drops out **with the node's WiFi pulled**. The backstop must work with no firmware
    in the path.
12. Gate node only: 10 kΩ pull-up on GPIO7 (RFID CS) fitted and measured. Without it
    the reader is driven by the ROM bootloader for 200 ms after every reset.
13. CT arrows point toward the load; both clamps clicked shut; leads not coiled around
    live conductors.
14. Photograph the finished DB with the cover off and the labels visible, and attach
    it to the job record. `install-survey.md` §15 explains why.
