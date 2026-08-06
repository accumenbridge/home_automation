# Veyviz — Pre-Quote Site Survey

**Fill this in at the customer's house, before quoting.** Every blank left empty
becomes a variation order later, and variation orders are how installs lose money and
customers lose patience. If you cannot answer a field, write `UNKNOWN` and why —
never leave it blank, because a blank reads as "no" to whoever prices the job.

Bring: a multimeter, a clamp meter, a torch, a screwdriver set, a tape measure, a
phone with the Veyviz surveyor app (or any WiFi analyser), a socket tester, and a
2 m step ladder.

**Time budget:** 60–90 minutes for a 3-bedroom house. 2–3 hours for a Business or
Gate site.

---

## 0. Job header

| Field | Value |
|---|---|
| Survey date | ____ / ____ / ________ |
| Surveyor name / ID | ______________________________ |
| Customer name | ______________________________ |
| Site address | ______________________________________________________ |
| District / Panchayat / Corporation | ______________________________ |
| Contact on site (name, phone) | ______________________________ |
| Decision maker if different (name, phone) | ______________________________ |
| **Owner resident abroad (NRI)?** | ☐ No ☐ Yes → country ____________ time zone offset ______ |
| Caretaker / keyholder (name, phone, how often they visit) | ______________________________ |
| Language for handover & app | ☐ Malayalam ☐ English ☐ Hindi ☐ Tamil |
| Site type | ☐ Independent house ☐ Villa in gated project ☐ Apartment ☐ Shop ☐ Office ☐ Restaurant ☐ Society gate ☐ Farm |
| Occupancy | ☐ Full-time ☐ Weekends only ☐ Vacant, caretaker visits ☐ Tenanted |
| Products discussed | ☐ Assure ☐ Living ☐ Vitals ☐ Guardian ☐ Gate ☐ Farm ☐ Business |
| Customer's stated problem, in their words | ______________________________________________________ |
| Building age / last rewiring | ______________ / ______________ |
| Is the house under construction or renovation now? | ☐ No ☐ Yes → chasing and conduit possible, note in §14 |

---

## 1. Incoming supply

| Field | Value |
|---|---|
| KSEB consumer number | ______________________________ |
| Tariff | ☐ LT-1A domestic ☐ LT-VII commercial ☐ LT-IV industrial ☐ Other ______ |
| Phase configuration | ☐ Single-phase 230 V ☐ **Three-phase 415 V** |
| Sanctioned / connected load | ____________ kW |
| Energy meter type | ☐ Electromechanical ☐ Static ☐ Smart/prepaid |
| Main switch / incomer rating | ____________ A, type ______________ |
| Incoming cable size | ____________ mm² |
| Measured L–N voltage (record time of day) | ________ V at ________ |
| Measured N–E voltage | ________ V |
| Typical outage pattern the customer reports | ☐ Rare ☐ Daily short ☐ Long monsoon outages ☐ Scheduled cuts, time ________ |
| Solar PV on site? | ☐ No ☐ Yes → ______ kW, ☐ on-grid ☐ off-grid ☐ hybrid; net metering ☐ Y ☐ N |

**If three-phase:** record which phase each automated circuit sits on. A Veyviz DB
module meters **one phase**, and its CTs and voltage tap must be on that same phase.

| Circuit | Phase (R/Y/B) |
|---|---|
| ______________________ | ______ |
| ______________________ | ______ |
| ______________________ | ______ |

> **N–E above 5 V is a finding, not a note.** It means a poor earth or a borrowed
> neutral. It will make the voltage and power readings wander and it is a safety
> matter regardless of Veyviz. Flag it in §16 and photograph the earth bar.

---

## 2. Distribution board inventory

| Field | Value |
|---|---|
| DB location | ______________________________ |
| DB make / model | ______________________________ |
| **DB enclosure material** | ☐ ABS/plastic ☐ **Metal** (→ node needs external antenna, §10) |
| Enclosure type | ☐ Surface ☐ Flush ☐ IP-rated outdoor, IP ______ |
| Total DIN ways | ______ |
| **Free (unused) DIN width** | ______ modules = ______ mm |
| Is there a second/sub DB? | ☐ No ☐ Yes → location ______________, repeat this section |
| Main RCCB present? | ☐ No ☐ Yes → ______ A / ______ mA |
| RCCB test button pressed and it tripped? | ☐ Yes ☐ **No → finding** ☐ Not tested (customer refused) |
| Separate earth bar present? | ☐ Y ☐ N |
| Spare neutral bar terminals | ______ |
| Busbar type | ☐ Comb/pin busbar ☐ Loop wired |
| Cover screws / access | ☐ Easy ☐ Painted shut ☐ Sealed by builder |
| Space around DB for the antenna gland | ☐ Yes ☐ No |

### 2.1 Way-by-way schedule

Copy the existing DB label if there is one, then **verify it** by switching each MCB
and seeing what actually goes off. Builder labels are wrong about a third of the time,
and a wrong label here puts a contactor on the wrong circuit.

| Way | MCB rating (A) | Curve (B/C) | RCBO? | Cable (mm²) | Circuit as labelled | Circuit **verified** as | Automate? |
|---|---|---|---|---|---|---|---|
| 1 | | | ☐ | | | | ☐ |
| 2 | | | ☐ | | | | ☐ |
| 3 | | | ☐ | | | | ☐ |
| 4 | | | ☐ | | | | ☐ |
| 5 | | | ☐ | | | | ☐ |
| 6 | | | ☐ | | | | ☐ |
| 7 | | | ☐ | | | | ☐ |
| 8 | | | ☐ | | | | ☐ |
| 9 | | | ☐ | | | | ☐ |
| 10 | | | ☐ | | | | ☐ |
| 11 | | | ☐ | | | | ☐ |
| 12 | | | ☐ | | | | ☐ |

### 2.2 DIN width required vs available

| Item | Modules |
|---|---|
| Veyviz DB module enclosure | 4 (budget 6) |
| 25 A 2-pole contactor × ______ switched circuits | ______ × 2 = ______ |
| Dedicated 6 A MCB for the Veyviz supply | 1 |
| **Total required** | ______ |
| **Free width available (from §2)** | ______ |
| **Shortfall** | ______ → ☐ none ☐ needs an extension box ☐ needs DB replacement |

---

## 3. Earthing

| Field | Value |
|---|---|
| Earth pit visible / accessible? | ☐ Y ☐ N ☐ Unknown |
| Number of pits | ______ |
| Earth conductor at DB, size and type | ______________________ |
| Measured N–E voltage (repeat from §1) | ________ V |
| Earth continuity at a socket (socket tester result) | ☐ Correct ☐ No earth ☐ L–N reversed ☐ Other ______ |
| Earth resistance, if a tester is available | ________ Ω |
| Gate / outbuilding has its own earth rod? (Gate installs) | ☐ Y ☐ N |

---

## 4. Inverter / UPS — read this section twice

| Field | Value |
|---|---|
| Inverter present? | ☐ No → skip to §5 ☐ Yes |
| Make / model | ______________________________ |
| Rating | ________ VA |
| **Waveform** | ☐ **Pure sine** ☐ **Modified / square / quasi sine** ☐ **Cannot determine** |
| How the waveform was determined | ☐ Nameplate ☐ Model number ☐ Manual ☐ Customer ☐ Dealer ☐ Scope |
| Battery type / capacity | ☐ Tubular ☐ Flat plate ☐ Li-ion; ________ Ah, ______ nos |
| Battery age | ________ years |
| Typical backup the customer reports | ________ hours |
| **Changeover type** | ☐ Built into the inverter ☐ External ATS ☐ Contactor ☐ Manual |
| **Does the changeover switch NEUTRAL as well as LIVE?** | ☐ Single-pole (live only) ☐ **Double-pole (live + neutral)** ☐ Unknown |
| Which circuits are on the inverter-backed rail? | ______________________________________________ |
| Is there a spare way on the backed rail for the Veyviz supply? | ☐ Y ☐ N |
| Is the geyser / pump / AC on the backed rail? | ☐ Y ☐ N — record which: ________________ |

### 4.1 Why the waveform question decides what we can sell

A BL0940 measuring a **modified sine** waveform cannot produce a trustworthy RMS
voltage or an active-power figure. The waveform is a chopped square; the RMS maths in
the chip assumes it is not. Veyviz firmware therefore publishes **`unavailable`** for
voltage, power and energy-rate whenever the house is running on a modified-sine
inverter, and keeps publishing **current**, which is still valid.

Practical consequences you must tell the customer at quote time, not at handover:

* During an outage on a modified-sine inverter, the app shows **no power or energy
  figures**, only current draw and on/off state. This is deliberate. Silence beats a
  wrong number, and a wrong number here becomes a wrong rupee figure.
* A house with frequent long outages and a modified-sine inverter will have gaps in
  its energy history. If the customer's main interest is **energy metering
  (Assure)**, quote a pure-sine inverter upgrade alongside, or set the expectation in
  writing.
* Control, safety interlocks and the wall switches are **unaffected**. Only
  measurement is.

### 4.2 If the waveform cannot be determined

Do not guess from the price or the brand. Record `UNKNOWN`, and either:

1. Photograph the nameplate and the model number (§15) so the office can look it up, or
2. Ask the customer for the invoice/manual, or
3. Book a 10-minute revisit with a scope or a true-RMS meter that reads crest factor.

**Default assumption if it stays unknown: modified sine.** Quote and set expectations
on that basis, and upgrade the expectation later if it turns out to be pure sine.

### 4.3 Changeover neutral — one line, big consequence

The DB module senses grid voltage **before** the changeover, so it can tell the
difference between "your power is out and the inverter is carrying you" and "your
device is offline". If the changeover is **double-pole**, the grid-side sense must be
referenced to the *grid* neutral, brought in as its own conductor. Tick the box
correctly or the install team will wire it to the load neutral, and during an outage
the grid-voltage reading will float to a stable, plausible, completely fictitious
number. See `wiring-and-pinmap.md` §4.6.

---

## 5. Loads to be automated

### 5.1 Geyser / water heater

| Field | Value |
|---|---|
| Present? | ☐ N ☐ Y — how many: ______ |
| Location(s) | ______________________________ |
| Rating | ________ kW (nameplate) |
| Tank capacity | ________ L |
| Type | ☐ Storage ☐ Instant ☐ Solar with electric backup |
| Dedicated MCB? | ☐ Y, way ______ ☐ N (shared with ______________) |
| Isolator switch at the bathroom? | ☐ Y ☐ N |
| Current control | ☐ Wall switch only ☐ Timer ☐ Nothing |
| Usual bath times | Morning ________ Evening ________ |
| Customer's complaint | ☐ Left on all day ☐ Not hot when needed ☐ Bill ☐ None |

### 5.2 Water pump

| Field | Value |
|---|---|
| Present? | ☐ N ☐ Y |
| Location of pump | ☐ Sump ☐ Well ☐ Borewell ☐ Terrace |
| Rating | ________ HP, ☐ single-phase ☐ three-phase |
| Starter | ☐ DOL ☐ Capacitor ☐ Star-delta ☐ Submersible control panel; make ____________ |
| Starter location | ______________________________ |
| Existing automatic controller / float switch? | ☐ None ☐ Mechanical float ☐ Electronic auto-starter, make ____________ |
| **Decision:** existing controller to be | ☐ Left in series as a backstop ☐ Removed (customer agreed, initial: ______) |
| Dedicated MCB? | ☐ Y, way ______ ☐ N |
| Does the pump ever run dry today? | ☐ N ☐ Y — how often ____________ |
| Customer's complaint | ☐ Overflow ☐ Ran dry ☐ Forgot to switch on ☐ Bill ☐ None |

### 5.3 Air conditioners

One row per unit. **Tonnage and remote model matter more than the AC brand** — the
remote is what decides the IR protocol.

| # | Room | Make | Model (indoor unit nameplate) | Tonnage | Inverter AC? | Remote model no. | Likely protocol | Dedicated MCB way |
|---|---|---|---|---|---|---|---|---|
| 1 | | | | | ☐ | | | |
| 2 | | | | | ☐ | | | |
| 3 | | | | | ☐ | | | |
| 4 | | | | | ☐ | | | |

Protocol shortlist to tick: ☐ Coolix (Voltas, many OEM) ☐ Daikin ☐ Panasonic ☐ LG
☐ Samsung ☐ Hitachi ☐ Midea/Carrier ☐ Whirlpool ☐ Unknown — capture a remote photo
(§15) and a raw IR dump at install.

**Per AC, the IR question:** stand where the presence node will be mounted and point
a remote at the indoor unit from there. Does it respond?

| # | Line of sight from the proposed node position | Distance (m) | Obstructions | Works from there? |
|---|---|---|---|---|
| 1 | ☐ Direct ☐ Bounced off a wall ☐ Blocked | | | ☐ Y ☐ N |
| 2 | ☐ Direct ☐ Bounced ☐ Blocked | | | ☐ Y ☐ N |
| 3 | ☐ Direct ☐ Bounced ☐ Blocked | | | ☐ Y ☐ N |

> IR is one-way. The AC never acknowledges. Veyviz detects a lost command by watching
> the AC's **power draw** and retrying — which only works if the AC circuit is
> metered or the unit is on a metered channel. If neither is true, record it: this
> customer's "AC not responding" complaints will be undiagnosable.

### 5.4 Other loads

| Load | Room | Rating (W) | Circuit / way | Automate? | Notes |
|---|---|---|---|---|---|
| Fridge | | | | ☐ (Vitals monitoring only) | |
| Washing machine | | | | ☐ | |
| Pooja lamp | | | | ☐ | |
| Outdoor / gate lights | | | | ☐ | |
| Borewell motor | | | | ☐ | |
| Aquarium / other always-on | | | | ☐ | |

---

## 6. Water storage

| Field | Value |
|---|---|
| Overhead tank capacity | ________ L |
| Tank material | ☐ Plastic (Sintex etc.) ☐ Concrete ☐ Steel |
| Tank internal height | ________ cm |
| **Distance from the proposed sensor mounting point to the MAX water level** | ________ cm (**must be ≥ 20 cm**) |
| Distance from the mounting point to the tank bottom | ________ cm (**must be ≤ 400 cm**) |
| Lid: openable, and is there a flat spot to mount on? | ☐ Y ☐ N |
| Inlet position relative to the centre of the lid | ______________________ (sensor must not sit over the inflow stream) |
| Safe ladder access to the tank? | ☐ Y ☐ N — if N, quote scaffolding |
| Cable route from tank to node, length | ________ m |
| Existing float switch in the tank? | ☐ N ☐ Y, working ☐ Y, not working |
| Sump / source | ☐ Sump tank ______ L ☐ Open well ☐ Borewell ☐ KWA direct |
| KWA supply schedule (if applicable) | Days ____________ Time ____________ |
| Observed fill time, tank empty → full | ________ min → implies ________ L/min |
| Typical daily consumption estimate | ________ L |
| Does the source run dry? | ☐ N ☐ Y — season/frequency ____________ |

---

## 7. WiFi and network

| Field | Value |
|---|---|
| ISP | ☐ BSNL ☐ Kerala Vision ☐ Asianet ☐ ACT ☐ Jio ☐ Airtel ☐ Other ______ |
| Plan speed (down/up) | ________ / ________ Mbps |
| Measured upload speed on site | ________ Mbps |
| Router make / model | ______________________________ |
| Router location | ______________________________ |
| Bands | ☐ 2.4 GHz ☐ 5 GHz ☐ Both; **2.4 GHz SSID separate?** ☐ Y ☐ N |
| 2.4 GHz channel in use | ______; congestion ☐ low ☐ medium ☐ high |
| Mesh / extenders present | ☐ N ☐ Y — how many ______, makes ______________ |
| Router admin access available? | ☐ Y (password known) ☐ N |
| Static IP / port forwarding possible? | ☐ Y ☐ N ☐ CGNAT |
| Customer willing to add a dedicated IoT SSID? | ☐ Y ☐ N |
| Power backup for the router? | ☐ N ☐ Y — on the inverter rail ☐ own mini-UPS |

> **The router being on the inverter rail matters more than anything else in this
> section.** If the router dies in every outage, remote visibility dies with it and
> every outage becomes a "system is down" call. If it is not backed, quote a small
> router UPS. It is the cheapest line item on the whole job and it removes an entire
> class of support ticket.

### 7.1 Signal strength survey — measure at the mount point, not in the middle of the room

Hold the phone **at the exact position and orientation the node will occupy**, wait
10 seconds for the reading to settle, and record the worst of three readings.
For a DB or a switch box, take a second reading **with the DB cover on / the plate
back in place**. Metal covers cost 15–25 dB.

**Pass thresholds:**

| RSSI | Verdict | Action |
|---|---|---|
| ≥ −67 dBm | **Pass** | Proceed. |
| −68 to −75 dBm | **Marginal** | Node will work but will drop during rain and when the microwave runs. Quote a mesh node or an external antenna. |
| < −75 dBm | **Fail** | Do not install here. Quote an AP, a mesh node, or an ESP32-C3-MINI-1U with an external antenna. |

| Location / proposed device | Open reading (dBm) | With cover/plate (dBm) | Verdict | Remedy quoted |
|---|---|---|---|---|
| DB (db_module) | | | | |
| Living switch board | | | | |
| Bed 1 switch board | | | | |
| Bed 2 switch board | | | | |
| Kitchen switch board | | | | |
| Bath 1 | | | | |
| Living presence node | | | | |
| Bed 1 presence node | | | | |
| Bed 2 presence node | | | | |
| Utility / pump room | | | | |
| Terrace (tank sensor cable end) | | | | |
| Gate / compound | | | | |

---

## 8. Wall switch boards

One block per switch board to be automated. **Take the plate off.** A survey done
with the plates on is a survey that will be wrong about neutral and depth, which are
the two things that decide the price.

### Board #____

| Field | Value |
|---|---|
| Room / location | ______________________________ |
| Plate brand & range | ☐ Anchor Roma ☐ Legrand Myrius ☐ Havells/Crabtree ☐ GM ☐ Schneider Livia ☐ Panasonic ☐ Other ____________ |
| Board size | ☐ 2M ☐ 3M ☐ 4M ☐ 6M ☐ 8M ☐ 12M |
| Box type | ☐ Metal ☐ PVC |
| **Clear depth behind the plate, measured** | ________ mm (**need ≥ 25 mm**) |
| **Neutral present in the box?** | ☐ **Yes** ☐ **No** ☐ Unsure (test and confirm) |
| Earth present in the box? | ☐ Y ☐ N |
| Number of ways on this board | ______ |
| Ways to be automated | ______ |
| Two-way / staircase switching on any way? | ☐ N ☐ Y — which ____________ |
| Fan regulator type | ☐ None ☐ Electronic/triac ☐ **Step (resistive)** ☐ Rotary |
| Is any way switching the NEUTRAL instead of the live? | ☐ N ☐ **Y → finding, must be corrected** |
| Existing wiring condition | ☐ Good ☐ Brittle/old ☐ Overcrowded box |

| Way | Load description | Room served | Load type (light/fan/socket/geyser/other) | Rating (W) | Veyviz channel | **Relay type required** |
|---|---|---|---|---|---|---|
| 1 | | | | | | ☐ Latching ☐ **Fail-open** |
| 2 | | | | | | ☐ Latching ☐ **Fail-open** |
| 3 | | | | | | ☐ Latching ☐ **Fail-open** |
| 4 | | | | | | ☐ Latching ☐ **Fail-open** |

**Relay type rule — apply it here, on site:**

* Light, fan, pooja lamp → latching (channels 1–3).
* **Geyser, pump, AC, any motor → fail-open, channel 4 only.**
* **A general-purpose socket that could one day take an iron, a room heater or an
  immersion rod → fail-open, channel 4.** Firmware does not enforce this one, because
  a socket is not a heating load until somebody plugs a heater into it. You are the
  enforcement.

Reason, if the customer asks: a latching relay holds its contact through a power cut.
That is right for a light and dangerous for a 3 kW geyser in an empty house.

> If a board needs neutral pulled in, price it here: ________ m of conduit,
> ________ m of cable, chasing ☐ Y ☐ N, making good ☐ Y ☐ N.

*(Copy this block for each board. Boards surveyed: ______)*

---

## 9. Rooms and presence nodes

One row per room where a presence node is proposed.

| Room | L × W (m) | Ceiling ht (m) | Proposed mount (wall/ceiling) | Mount height (m) | Boresight points at | Distance to the far wall (m) |
|---|---|---|---|---|---|---|
| | | | | | | |
| | | | | | | |
| | | | | | | |
| | | | | | | |

### 9.1 The partition question — this is the one that causes callbacks

For each proposed node, walk the boresight line and write down **what is behind the
far wall**. mmWave passes through drywall, plywood and thin block. It does not pass
through 9-inch masonry or concrete.

| Room | Far wall construction | ☐ SOLID ☐ **THIN** ☐ OPEN | What is on the other side | Occupied by whom |
|---|---|---|---|---|
| | | | | |
| | | | | |
| | | | | |
| | | | | |

**If any far wall is THIN and there is a person on the other side of it** (a
neighbour's bedroom, the next bedroom of the same house, a shared apartment wall),
flag it now:

* the node's max range must be configured to stop short of that wall, **or**
* the node must be re-aimed at masonry, **or**
* the customer must accept per-zone tuning time at commissioning (30 minutes per
  affected room, see `calibration.md` §2).

Whichever it is, it goes in the quote.

### 9.2 Radar false-motion sources per room

| Room | Ceiling fan in the beam? | AC discharge in the beam? | Curtains in a draught? | Aquarium / water feature? | Pets (size) | Reflective metal wardrobe? |
|---|---|---|---|---|---|---|
| | ☐ | ☐ | ☐ | ☐ | | ☐ |
| | ☐ | ☐ | ☐ | ☐ | | ☐ |
| | ☐ | ☐ | ☐ | ☐ | | ☐ |

### 9.3 Light levels

| Room | Window direction | Measured daytime lux at the node position | Curtains usually | Notes |
|---|---|---|---|---|
| | | | ☐ open ☐ closed | |
| | | | ☐ open ☐ closed | |

*(The daylight-suppression rule uses a 300 lx threshold. A room that never reaches
300 lx in daylight will switch its lights on in the afternoon and the customer will
call it a fault.)*

---

## 10. Hub siting

| Field | Value |
|---|---|
| Proposed hub location | ______________________________ |
| Mains socket within 1.5 m? | ☐ Y ☐ N |
| **Socket on the inverter-backed rail?** | ☐ Y ☐ N |
| Ethernet run to the router possible? | ☐ Y, ______ m ☐ N (WiFi only) |
| WiFi RSSI at the hub position | ________ dBm |
| Ventilated? Not in a sealed cabinet, not above the DB? | ☐ Y ☐ N |
| Ambient temperature concern (attic, near geyser, direct sun)? | ☐ N ☐ Y ____________ |
| Physically secure from tampering / children? | ☐ Y ☐ N |
| Distance to the furthest node | ________ m, through ______ walls |

---

## 11. Gate installs (Gate)

| Field | Value |
|---|---|
| Gate type | ☐ Swing ☐ Sliding ☐ Boom barrier ☐ Barrier + swing |
| Barrier / operator make & model | ______________________________ |
| Existing controller present? | ☐ Y ☐ N |
| **Dry-contact OPEN / CLOSE input terminals available on the controller?** | ☐ Y ☐ N ☐ Unknown |
| Limit switches accessible? | ☐ Y ☐ N |
| Safety photocell present? | ☐ N ☐ Y — **wired NC?** ☐ Y ☐ N ☐ Unknown |
| Loop detector present? | ☐ N ☐ Y, make ____________ |
| Mains power at the pillar | ☐ Y ☐ N; on inverter rail ☐ Y ☐ N |
| Earth rod at the pillar | ☐ Y ☐ N |
| WiFi RSSI at the pillar | ________ dBm; needs ☐ mesh ☐ PoE + AP ☐ LAN |
| Number of residents / vehicles to enrol | ______ |
| Existing RFID tags in use (make, frequency) | ______________________________ |
| Peak vehicles per hour | ______ |
| Visitor handling today | ______________________________ |
| **ANPR:** camera position, distance to plate, angle | ______ m, ______ ° off-axis |
| Night lighting at the plate position | ☐ Adequate ☐ Needs IR illuminator ☐ Needs a lamp |
| Vehicle stops before the camera, or rolls through? | ☐ Stops ☐ Rolls |

---

## 12. Camera and NVR inventory (Business)

| # | Location | Make / model | Resolution | PoE or DC | **RTSP reachable?** | Credentials available? | ONVIF? | Notes |
|---|---|---|---|---|---|---|---|---|
| 1 | | | | | ☐ | ☐ | ☐ | |
| 2 | | | | | ☐ | ☐ | ☐ | |
| 3 | | | | | ☐ | ☐ | ☐ | |
| 4 | | | | | ☐ | ☐ | ☐ | |
| 5 | | | | | ☐ | ☐ | ☐ | |
| 6 | | | | | ☐ | ☐ | ☐ | |

| Field | Value |
|---|---|
| NVR / DVR make & model | ______________________________ |
| Channels total / used / free | ______ / ______ / ______ |
| Storage and retention days | ________ TB, ________ days |
| Is the NVR on the same LAN as the hub? | ☐ Y ☐ N ☐ Separate VLAN |
| Free switch ports | ______ |
| NVR on a UPS? | ☐ Y ☐ N |
| Installer who owns the CCTV (name, phone) | ______________________________ |
| Customer authorises Veyviz to access the streams? | ☐ Y (signed) ☐ N |

> If RTSP is not reachable and the CCTV installer will not give credentials, the
> edge-vision features cannot be quoted. Say so before the customer pays for them.

---

## 13. Business / Farm extras

| Field | Value |
|---|---|
| Operating hours | ______________________________ |
| Number of staff with app access | ______ |
| Cold storage / freezer present? (Vitals) | ☐ N ☐ Y — ______ units, temperature alarm needed at ______ °C |
| Signage / display lighting to schedule | ______________________________ |
| Farm: irrigation valves, count and type | ______________________________ |
| Farm: distance from the hub to the furthest valve | ________ m |
| Farm: is there mains at the field, or does it need solar? | ☐ Mains ☐ Solar |

---

## 14. Civil and access work required

| Item | Needed? | Quantity | Note |
|---|---|---|---|
| Conduit and chasing for a switch-box neutral | ☐ | ______ m | |
| DB extension box / DB replacement | ☐ | | |
| Cable tray or conduit to the tank | ☐ | ______ m | |
| Scaffolding / ladder access to the tank or terrace | ☐ | | |
| Making good (plaster, paint) | ☐ | | |
| Mesh node / additional AP | ☐ | ______ nos | |
| Router UPS | ☐ | | |
| Earth improvement | ☐ | | |
| Permission needed (apartment association, society) | ☐ | | Contact: ____________ |

---

## 15. Photographs — mandatory

Take every one of these. Name each file `<job-id>_<number>_<short-name>.jpg`. They are
not decoration: each one answers a specific question that will be asked later, by
someone who is not standing in the house.

| # | Photograph | Why it matters later |
|---|---|---|
| 1 | DB with the cover **on**, from 1 m back | Establishes the model and the mounting position; lets the office check the free width claim against reality. |
| 2 | DB with the cover **off**, whole board in frame | The single most-referenced photo on any job. Confirms way count, free DIN width, busbar type and cable discipline before anyone travels with a contactor. |
| 3 | Close-up of the MCB ratings and the existing labels, readable | The way schedule in §2.1 gets typed up from this. Prevents a contactor being sized for a 32 A circuit off a mis-remembered 16 A. |
| 4 | Incomer, main switch and RCCB | Confirms the RCCB rating and whether the Veyviz supply can sit downstream of it. |
| 5 | Energy meter with the consumer number readable | Ties the install to the KSEB account for tariff and billing features. |
| 6 | Earth bar and neutral bar, close-up | Settles the borrowed-neutral and earthing arguments. If §1 showed N–E above 5 V, this photo is the evidence. |
| 7 | **Inverter nameplate, model number readable** | The waveform question (§4) is answered from this photo by the office when the site call was inconclusive. Do not substitute a photo of the front panel. |
| 8 | Inverter changeover wiring, cover off | Shows single-pole vs double-pole, which decides how the grid-side sense is referenced. |
| 9 | Battery bank with the date sticker if any | Sets the backup-time expectation the customer will be quoted. |
| 10 | Each switch board, plate **on**, with the room visible | Establishes the plate range for the replacement plate and the aesthetic the customer expects. |
| 11 | **Each switch board, plate off, box interior in frame with a tape measure showing depth** | Proves depth ≥ 25 mm and shows whether neutral is present. This is the photo that stops a module arriving that will not fit. |
| 12 | Geyser and its isolator switch | Confirms rating, tank size and whether an isolator already exists. |
| 13 | Pump, its starter, and the starter's terminals | Decides whether the contactor goes at the DB or at the starter, and whether an existing auto-controller is in the way. |
| 14 | Sump / well / source | Shows how the dry-run condition will actually present itself. |
| 15 | **Overhead tank: outside, and lid open showing the inside** | Confirms the ≥ 20 cm sensor offset, the mounting flat, and whether the inlet stream is under the proposed mount point. |
| 16 | Each AC indoor unit, with its nameplate | Model number decides the IR protocol. |
| 17 | **Each AC remote, front, buttons readable** | The remote model number is a better protocol predictor than the AC brand. |
| 18 | The view from each proposed presence-node position, along its boresight | Lets the commissioning engineer see the fan, the curtain, the far wall and the doorway without revisiting. Attach the partition finding from §9.1 to it. |
| 19 | Router and its immediate surroundings | Confirms band, position and whether it is on the inverter rail. |
| 20 | Proposed hub position | Confirms socket, ventilation and cable route. |
| 21 | Gate: barrier controller with the terminal strip readable *(Gate installs)* | Decides whether dry-contact OPEN/CLOSE inputs exist, which is the whole feasibility question. |
| 22 | Gate: the approach, from where the ANPR camera would sit *(Gate installs)* | Shows plate angle, distance and night lighting. |
| 23 | NVR front and rear, and the switch it plugs into *(Business)* | Confirms free channels and LAN topology. |
| 24 | Anything you flagged as a finding in §16 | A finding without a photograph gets argued about. A finding with one gets fixed. |

---

## 16. Findings and risks

Anything that is unsafe, non-compliant, or will cause a support call. Write it here,
photograph it, and tell the customer verbally before you leave.

| # | Finding | Severity | Photo # | Customer told? | Action |
|---|---|---|---|---|---|
| 1 | | ☐ Safety ☐ Blocks install ☐ Degrades a feature | | ☐ | |
| 2 | | ☐ Safety ☐ Blocks install ☐ Degrades a feature | | ☐ | |
| 3 | | ☐ Safety ☐ Blocks install ☐ Degrades a feature | | ☐ | |
| 4 | | ☐ Safety ☐ Blocks install ☐ Degrades a feature | | ☐ | |

Standing severity guidance: no RCCB, an RCCB that does not trip on test, N–E above
5 V, a switched neutral, or a switch box with no earth are **Safety** findings and are
raised regardless of whether they affect the Veyviz job.

---

## 17. Bill of materials derived from this survey

| Device | Qty | Where |
|---|---|---|
| DB module (db_module) | | |
| 25 A 2-pole contactor | | |
| Split-core CT, 100 A : 50 mA | | |
| Switch module 4-channel, L-L-L-N (switch4) | | |
| Presence node (presence) | | |
| Utility node (utility) | | |
| JSN-SR04T + cable, ______ m | | |
| Gate node (gate) | | |
| Hub | | |
| Mesh node / AP | | |
| Router UPS | | |
| External antenna kit | | |
| Conduit / cable / civil | | |

---

## 18. Expectations set with the customer (tick when said out loud)

☐ Wall switches keep working with the internet down, the hub off, and the cloud
unreachable. The reflex is on the device.
☐ Wall switches become **toggle** switches — the rocker position stops matching the
load once the app is used.
☐ A **triple flip within 3 seconds** puts that light under manual hold for 2 hours and
automation leaves it alone.
☐ The geyser and the pump **always come back OFF** after a power cut. They will never
re-energise themselves. This is deliberate and cannot be configured away.
☐ On a **modified-sine inverter**, power and energy figures show as unavailable during
an outage. Current and control still work.
☐ mmWave presence needs 20–30 minutes of tuning per room at commissioning, and a
follow-up visit is normal if the room has a thin partition.
☐ IR control of an AC is one-way; if the line of sight is blocked the command is lost
silently and Veyviz retries by watching power draw.
☐ Cloud is for remote access, alerts and backup only. Control never traverses the
cloud.

---

## 19. Sign-off

| | Name | Signature | Date |
|---|---|---|---|
| Surveyor | | | |
| Customer / representative | | | |

Quote reference raised: ______________________  Target install date: ____ / ____ / ______
