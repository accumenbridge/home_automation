# Veyviz — Field Failure Runbook

**Audience:** the support engineer on the phone, and the technician who gets sent if
the phone does not fix it.

Ten failures, ranked by how often this architecture will actually produce them. Each
one gives you the symptom **as the customer says it**, the causes **ranked by
probability**, the diagnosis **in order**, the fix, and how to stop it recurring.

Numbers marked **(TCB)** are *to confirm on first bench unit* — the value we design
against until the hardware says otherwise.

---

## 0. How to read this runbook

### 0.1 The four layers, and who owns a fix

| Layer | What lives there | Fixable remotely? |
|---|---|---|
| **Device** | ESP32-C3 node. Relay contacts, wall-switch reflex, pump interlocks, restore policy, raw sensor publication. | Config and firmware, **yes**, through the hub. Wiring and relay type, **no** — that is a visit. |
| **Hub** | Home Assistant on site. Every automation, every decision, every schedule. Talks to devices over the encrypted ESPHome native API on the LAN. | **Yes**, through the tunnel. This is where most fixes land. |
| **Cloud** | Remote access, alerting, backup, the tunnel itself. | **Yes.** |
| **App** | Phone client. Display and command origination only. | **Yes**, via release or server-side config. |

**The architectural promise: control never traverses the cloud.** The app on the house
WiFi talks to the hub on the LAN; the hub talks to devices on the LAN. The cloud is in
the path only for remote access and alerts. When you are diagnosing "slow" or "did not
work", the first question is always *which of those paths was actually in use*.

The second promise: **anything fixable remotely is fixable through the tunnel.**
If a fix needs a person on site, say so early — the customer would rather hear
"Tuesday morning" at minute two than at minute forty.

### 0.2 First five minutes, every ticket

Before you form a theory, read four things:

1. **`uptime`** on the affected device. A small number means it rebooted recently, and
   that reframes the whole ticket.
2. **`wifi_signal`** (dBm). Worse than **−75 dBm** and you are looking at a radio
   problem wearing a costume.
3. **`grid_voltage`** on the DB module. `0.0` means the customer's mains is out right
   now, whatever else they are telling you.
4. **Hub reachable through the tunnel?** If not, go straight to §10 — you cannot
   diagnose anything else until you can see.

Then ask the customer one question: **"Does the wall switch work?"** It splits the
problem in half faster than anything else you can do, because the wall-switch reflex
runs on the ESP32 and depends on nothing else being alive.

### 0.3 Things that are working as designed, and will be reported as faults

Recognise these instantly. They account for a large share of tickets.

* **The geyser and the pump are OFF after a power cut, always.** They are on fail-open
  relays with `RestoreMode.ALWAYS_OFF`. This is not a bug and cannot be configured
  away. §4.
* **A light IS back on after a power cut.** Latching relay, `SENSE_ACTUAL`. Also
  correct. §1.
* **The wall switch is now a toggle.** Rocker position no longer means anything once
  the app has been used. §2.
* **Power and energy read `unavailable` during an outage on a modified-sine
  inverter.** Deliberate: silence beats a wrong number. Current still reads. §6.
* **`grid_voltage` reads `0.0`, not `unavailable`, during an outage.** Zero volts on
  the mains side is a true reading. §1.
* **Every node's status LED blinks slowly while the hub is down.** "No hub client
  connected" is a warning condition, so a hub outage produces a house full of blinking
  nodes and a call that sounds much worse than it is. §10.
* **A firmware update or a node reboot briefly opens the coil-held (fail-open)
  channels.** For the few hundred milliseconds of reset and init the GPIO pads sit at
  their reset default — input, no drive — so the coil genuinely releases. On a light
  that is a blink. On an AC or a fridge it can start the compressor's ~3-minute
  restart lockout, and the customer sees "the AC stopped and won't come back". Wait
  it out. §8.

---

## 1. "Everything stopped working after the current went and came back"

*Also arrives as: "the app says device offline since yesterday", "only the bedroom is
missing", "it was fine before the power cut".*

**Owns the fix:** device (power path / radio) → hub → cloud. Remote diagnosis, usually
an on-site fix if the node is genuinely down.

### Likely causes, ranked

1. **The node is not on the inverter-backed rail and the mains is still off.** Most
   common by a distance during monsoon. The node is not faulty; it has no supply.
2. **The router came back slower than the node, and the node exhausted its retry
   window.** Node is powered and running the wall-switch reflex fine; it just has no
   association. Very common where the router is not backed up.
3. **The MCB or RCCB feeding the node tripped** on the surge when supply returned, and
   nobody looked at the DB.
4. **Brownout reset loop.** Supply is back but sagging; the node boots, WiFi TX pulls
   the rail down, it resets. `uptime` stays under 60 s and `boot_count` climbs.
5. **Undersized bulk capacitance** on the node's 3V3 rail — the same symptom as (4)
   but reproducible when a relay pulses. A board fault, not a site fault.
6. **The hub is the thing that is actually offline**, and every device looks offline
   because nothing is reading them. Go to §10.
7. **The node's flash was corrupted** by a power cut during a write. Rare. Last on the
   list, and people reach for it first.

### Diagnose, in order

1. `grid_voltage` on the DB module. `0.0` → the mains is out at the house right now.
   Say so and stop; there is no fault. If the DB module itself is unreachable *and*
   the customer confirms the power is on, it is not on the backed rail — go to step 3.
2. Which devices are missing? **All of them** → hub or router (§10). **One** → that
   node.
3. Ask the customer to look at the DB and read out any MCB that is down, and whether
   the RCCB has tripped. Reset is theirs to do; watch whether the node comes back.
4. If the node reappears, read `uptime` and the `device.boot` event count over the
   last hour. **Repeated boots with uptime under 60 s = brownout loop**, not a network
   problem.
5. If it never reappears, ask for the **status LED** — and read it correctly. This is
   ESPHome's `status_led`, and it is **dark when healthy**, not lit:

   | LED | Meaning |
   |---|---|
   | **Dark** | Either perfectly healthy (powered, associated, hub connected) **or completely unpowered.** The LED cannot tell those apart. |
   | **Slow blink** | The chip is running but something is missing — no WiFi, or WiFi up with no hub client connected. |
   | **Fast blink** | Fault, or not yet booted. |

   Because dark is ambiguous, resolve it with a second signal: **ask them to flip the
   wall switch.** A click means the chip is alive and you have a radio or hub problem;
   silence means no supply.
6. Slow blink → radio or hub. Check `wifi_signal` history from before the outage. If
   it was already −70 dBm or worse, the outage did not cause this, it exposed it.

### Fix

* Mains still out: nothing to do. Set expectations.
* Node not on the backed rail: move its supply to the inverter-backed rail. **Visit.**
  For a DB module this is a dedicated 6 A MCB on the backed side
  (`wiring-and-pinmap.md` §4.2).
* Router not backed: fit a small router UPS. Cheapest fix in the catalogue and it
  removes an entire ticket class.
* Brownout loop: measure the node's rail under WiFi TX. Under-voltage → SMPS or bulk
  capacitance. **Board swap.**
* Corrupt flash: reflash on site over USB, or swap the node and bring it back.

### Prevent

* **Every Veyviz node goes on the inverter-backed rail, and so does the router.** Make
  it a line item on every quote, not an upsell.
* Survey §4 records which circuits are backed; §7 records whether the router is.
* Alert on `boot_count` rising more than **3 times in an hour** — that catches a
  brownout loop weeks before the customer notices.
* Say at handover: *"A power cut turns lights back on and leaves the geyser and pump
  off. That is deliberate."*

---

## 2. "The wall switch works but the app doesn't turn it on"

*Also: "the app shows it on but the light is off", "it worked yesterday, now the app
button does nothing".*

**Owns the fix:** hub (usually), device (occasionally), app (rarely). Nearly always
remote.

This split — local control alive, remote control dead — is diagnostically rich. The
wall-switch reflex is GPIO-to-relay on the ESP32 and needs nothing else. So if the
switch works and the app does not, **everything between the app and the relay is
suspect, and the relay is not.**

### Likely causes, ranked

1. **A manual hold is active on that channel.** Somebody flipped the wall switch three
   times inside 3 seconds — often just fiddling — which raises a **2-hour manual
   hold** (`hold1..hold4`) and takes the channel out of automation. This is the single
   most common cause and almost nobody guesses it.
2. **The node has lost WiFi** but is still running. Reflex works, API does not.
3. **The hub lost its API connection** to that node (wrong or rotated encryption key
   after a re-flash; the hub is retrying with backoff and never succeeding).
4. **The app is talking to the cloud, not the LAN**, and the cloud path is degraded.
   See §3.
5. **Automation conflict on the hub** — a schedule or a presence rule turns the load
   straight back off, so the app "does nothing" when in fact it did something for
   400 ms.
6. **The relay channel is fine, the load is not** (blown lamp, tripped MCB on that
   circuit). The switch "works" because the customer heard the click.
7. **Stale app state.** The app shows a state the hub disagrees with. Bottom of the
   list.

### Diagnose, in order

1. Read **`hold1..hold4`** for that channel. `true` → found it. Also check the
   `hold.set` event and its timestamp; it usually matches the moment the customer says
   things stopped working.
2. Read `wifi_signal` and `uptime` on the node. `unavailable` WiFi signal with the
   relay still responding to the wall switch = radio down, chip alive.
3. From the hub, check the API connection state to that node and its drop count. A
   climbing drop count with successful reconnects = marginal radio. Drops with
   **authentication** failures = key mismatch.
4. Send a switch command from the **hub** (not the app) and watch `relay.changed`. If
   the hub can drive it and the app cannot, the fault is above the hub — go to §3.
5. If `relay.changed` fires on then off within a second or two, an automation is
   fighting you. Read the hub log for what followed.
6. Ask the customer to try another load on the same circuit, or read
   `meter_current` while the relay is commanded on. Relay closed, zero current = the
   load or its circuit, not Veyviz.

### Fix

* Manual hold: clear it from the app or the hub (`hold<N>` off), or wait it out — it
  self-releases after 2 hours. Then **explain the triple flip to the customer**, or
  they will do it again this week.
* Radio down: §1 and §3 remedies — reposition, mesh node, external antenna.
* Key mismatch after a re-flash: push the correct API encryption key to the hub. Hub
  layer, remote.
* Automation conflict: fix the rule. Hub layer, remote.
* Dead load: customer's electrician.

### Prevent

* Put the manual-hold state **on the app's device card** where it is visible, not
  buried in settings. A hold that is invisible is a support ticket.
* Handover script: *"Three quick flips puts that light on manual hold for two hours,
  and automation will leave it alone. Three more flips, or the app, clears it."*
* Alert when a node's API drop count exceeds **5 in an hour** — that is a marginal
  radio announcing itself before the customer does.

---

## 3. "The app is very slow — it takes ten seconds to turn on a light"

**Owns the fix:** app (path selection) → cloud (tunnel) → hub. Always remote.

### The mechanism, which you must understand before diagnosing

The app has two routes to the hub:

* **Local:** phone on the house WiFi → hub on the LAN → device on the LAN. Expected
  end-to-end **under 300 ms (TCB)**.
* **Remote:** phone → cloud → tunnel → hub → device. Expected **1–3 s**, and entirely
  at the mercy of the house's upload bandwidth.

"Slow" almost always means **the app is on the remote path while standing inside the
house.** Control has not moved to the cloud — the promise holds — but the *command*
took the scenic route to reach the LAN.

### Likely causes, ranked

1. **Phone on mobile data with WiFi off, or on a WiFi network that cannot reach the
   hub** (guest SSID, 5 GHz SSID isolated from the IoT VLAN, client isolation on).
   Remote path in use, at home.
2. **The app has not re-detected the local hub** after a network change, and is
   sticking to the tunnel.
3. **House upload bandwidth is saturated** — a CCTV NVR uploading, someone on a video
   call. The tunnel is the first thing to suffer.
4. **CGNAT / poor tunnel route.** Consistently slow from everywhere, including from
   another city.
5. **Hub is loaded** — a database that has grown without bound, a recorder writing
   every state change to an SD card.
6. **The device itself is slow to respond** because its radio is marginal and every
   command is retried. Check `wifi_signal`.
7. **Router client isolation / AP isolation** is on, so the phone can reach the
   internet but not the hub. Presents as "always slow at home, fine when away", which
   feels backwards and is diagnostic.

### Diagnose, in order

1. Ask: **"Are you at home right now, and is your phone on the house WiFi?"** Then
   check what the app reports as its connection mode. If it says remote while the
   customer is at home, you have it.
2. Compare: same command from **inside** the house on WiFi vs **outside** on mobile
   data. Similar latency both ways = the app never uses the local path.
3. From the hub, time a direct command to the device. Fast at the hub, slow from the
   app = everything above the hub. Slow at the hub too = §2 or §1 territory.
4. Check the site's measured **upload** speed (survey §7) and what else is using it.
5. Check hub CPU, and database size and growth rate.
6. Router: is the phone's SSID the same broadcast domain as the hub? Is client
   isolation on? Is there a guest network in play?

### Fix

* Local discovery: put the hub and the phone on the same subnet; disable client/AP
  isolation; make sure mDNS is not blocked. Router config — customer's router, our
  instructions.
* Hub reachable at a **fixed IP or a stable hostname**, so the app's local path does
  not depend on a DHCP lease that moved.
* Bandwidth: schedule NVR uploads outside peak hours, or cap them.
* Hub load: trim the recorder to the entities that matter and set a retention purge.
  Hub layer, remote.
* Marginal device radio: §1 remedies.

### Prevent

* Make the app **show which path it is using**, plainly. A user who can see "local"
  vs "remote" stops reporting the remote path as a fault.
* Commission with a **fixed IP for the hub** and mDNS verified working. Add it to the
  install checklist.
* Record upload bandwidth at survey (§7) and set expectations for remote control on a
  1 Mbps upload link.

---

## 4. "There was no hot water this morning"

**Owns the fix:** hub (schedule) most often; device (contactor) sometimes; the
customer's geyser sometimes. Diagnosis remote; some fixes need a visit.

### Likely causes, ranked

1. **There was a power cut overnight, and the geyser channel came back OFF** — as it
   must — while the schedule that would have turned it on had already fired, or fires
   only on a state change it never saw. The correct behaviour, badly presented.
2. **A manual hold on the geyser channel** (§2), or holiday/vacant mode still armed
   after the family got back.
3. **Schedule not armed, or armed in the wrong time zone / for the wrong day.** Check
   what the customer actually set versus what they think they set.
4. **The geyser's own MCB is off, or its bathroom isolator is off.** Extremely common
   and nothing to do with us.
5. **Contactor coil failed, or the pilot relay failed.** Firmware commands on;
   `pump`-style intent is on; no current flows.
6. **The geyser element or thermostat has failed.** Contactor closed, current flowing
   normally, no heat — the customer's appliance.
7. **The tank had no water** (see §5), so hot water never arrived even though the
   geyser heated.

### Diagnose, in order

This is the sequence that makes the metering earn its keep. Do it in this order and
you will name the layer in under three minutes.

1. Read `grid_voltage` history for last night. **Was there an outage?** If yes, and
   the geyser relay shows `off` since the `device.boot` event, cause (1) is confirmed:
   the channel is `ALWAYS_OFF` on restore by design.
2. Read the geyser channel's `hold` entity and the house mode. Held or vacant → found
   it.
3. Read the hub's schedule for the geyser and its last trigger time. Did it fire?
4. Read the geyser channel relay state and **`meter_b_current`** (the geyser CT) for
   the scheduled window:
   * Relay **off**, no schedule trigger → hub/schedule fault. Remote fix.
   * Relay **on**, current **0.0 A** → the command reached the contactor and nothing
     is drawing. Contactor coil, wiring, MCB, isolator or a dead element. **Visit.**
   * Relay **on**, current ~13 A for a 3 kW element, no hot water → the geyser worked.
     Look at water: §5, or a mixer/plumbing problem.
   * Relay **on**, current present but **half** what the nameplate implies → one
     element leg or a failing thermostat. The customer's appliance; tell them what you
     measured.
5. Check `energy` accumulated on that channel overnight. Zero energy with a fired
   schedule is the same finding as (4b) but survives the customer having reset things
   before calling.

### Fix

* Post-outage: re-trigger the geyser now, and change the hub rule from "fire at 05:30"
  to "ensure ON between 05:30 and 06:30", so a device that rebooted inside the window
  is caught up. **Hub layer, remote, and it should be the default rule shape.**
* Hold or vacant mode: clear it. Remote.
* Schedule wrong: fix it. Remote.
* Contactor/coil: replace. Visit.
* Element/thermostat: the customer's plumber or electrician. Give them the measured
  current — it saves an argument.

### Prevent

* **Never write a geyser schedule as a one-shot at an instant.** Write it as a
  maintained state across a window, so a reboot inside the window self-corrects. This
  is the direct consequence of `ALWAYS_OFF` and should be the platform default.
* Alert the customer when a scheduled geyser run draws **no current** — tell them
  before the cold shower, not after.
* At handover: *"After a power cut, the geyser will be off. That is on purpose — it
  must never switch itself on in an empty house. The morning schedule will still run."*

---

## 5. "The pump is not filling the tank" / "the pump ran but no water came"

**Owns the fix:** device (interlocks are on the node, by design) → hub → the
customer's plumbing. Diagnosis remote, most fixes on site.

### Likely causes, ranked

1. **The source is dry** and the dry-run interlock is doing its job. `pump_lockout` =
   `dry_run`. Very common in summer and on KWA-scheduled supply.
2. **Overflow lockout latched** at ≥ 98 % and the tank has since been drawn down but
   the customer is looking at a stale app screen.
3. **`tank_distance` is `unavailable`** — the ultrasonic is out of its valid range
   (below 20 cm or above 400 cm) or has failed, so the level logic has nothing to work
   with.
4. **The ultrasonic is reading the inflow stream or a condensation-fogged
   transducer**, giving a permanently "full" or permanently "empty" reading.
5. **Contactor did not pull in** — `pump` on, `pump_running` off, no lockout.
6. **The pump ran but did not deliver:** foot valve lost prime, suction leak, closed
   valve, blocked strainer. Contactor closed, motor current normal, tank level flat.
7. **A second controller** — the customer's old auto-starter or a mechanical float —
   is in circuit and overriding.

### Diagnose, in order

The design gives you a very sharp tool here: **`pump` is the commanded intent and
`pump_running` is the contactor aux contact, which is the truth. When they disagree, an
interlock refused, and `pump_lockout` says which.**

1. Read `pump`, `pump_running`, `pump_lockout` together.
   * `pump` on, `pump_running` off, lockout `dry_run` → source is dry. Correct
     behaviour. Check the sump/well.
   * `pump` on, `pump_running` off, lockout `overflow` → tank was full. Check
     `tank_level`.
   * `pump` on, `pump_running` off, lockout `none` → **contactor or its coil circuit
     failed.** Visit.
   * `pump` on, `pump_running` on, tank level flat over 15 minutes → the pump ran and
     delivered nothing. Plumbing.
2. Read `tank_distance`. `unavailable` → sensor out of range or dead; go to §5 fix
   list. A plausible but frozen number over 30 minutes with the pump running is a
   stuck sensor, which is worse than an unavailable one because nothing flagged it.
3. Read `pump_runtime_today`. A long runtime with a flat level is (6). A zero runtime
   with an on command is (5).
4. Check the events: `pump.dry_run_blocked` and `pump.overflow_blocked` counts over
   the last week. A pattern of dry-run blocks at the same time every day is a KWA
   supply schedule, not a fault.
5. Ask whether an old automatic pump controller is still wired in.

### Fix

* Dry source: nothing to fix; tell the customer when the source comes back. If it is
  KWA-scheduled, move the pump window in the hub to match.
* Stale overflow lockout: it clears on its own as level drops; if it has not, the level
  reading is the problem — go to (3).
* Ultrasonic out of range: re-check `sensor_offset_cm` ≥ 20 cm and the mount position
  (`calibration.md` §3). Move it off the inflow, dry and re-seal the transducer, seal
  the cable entry against condensation. Visit.
* Contactor failure: replace. Visit.
* No delivery: plumber — prime the foot valve, check the strainer and the valves. Give
  them the runtime and the flat-level evidence.
* Second controller: remove it or leave it deliberately in series, and **record the
  decision**. Never leave two controllers arguing.

### Prevent

* Keep the mechanical high-level float wired in series as a hardware backstop, and
  prove it works with the node's WiFi pulled (`calibration.md` §3.7). Firmware
  interlocks plus a mechanical backstop is the whole safety argument.
* Alert on **pump running for more than 15 minutes with less than 5 % level rise
  (TCB)** — that catches a lost prime the same day rather than on the electricity bill.
* Alert on **`tank_distance` unavailable for more than 30 minutes**.
* Survey §6 records the observed fill rate; the "no delivery" alert threshold comes
  from it, per site.

---

## 6. "The units shown in the app are wrong" / "it says the geyser used nothing"

**Owns the fix:** device (CT wiring) or physics (inverter waveform). Diagnosis remote,
CT fixes on site.

### Likely causes, ranked

1. **The house was on a modified-sine inverter** and voltage/power/energy correctly
   read `unavailable` for that period, leaving a gap the customer reads as "wrong".
   The most common cause in Kerala, by far, and it is not a fault.
2. **The CT is around both live and neutral.** Net current ≈ 0, so the meter reads
   ~0 W with a 3 kW load running. Reads as "the geyser used nothing".
3. **The CT is reversed** — arrow toward the supply instead of the load. Power reads
   **negative**. Firmware does not silently take the absolute value, because that
   would also destroy solar-export detection, so the negative number is the intended
   diagnostic.
4. **The CT is on the wrong circuit** — the way schedule was wrong, or a builder's
   label was believed. Numbers are plausible and attached to the wrong load.
5. **The CT has not clicked fully shut.** Reads 10–40 % low, stably, and looks exactly
   like a calibration error.
6. **Three-phase: CT and voltage tap on different phases.** Power multiplied by
   cos(120°) = −0.5. Large, stable, negative, entirely plausible-looking.
7. **Neutral reference borrowed from a different bar**, so the voltage is wrong and
   every power figure with it.
8. **Genuine calibration drift or a wrong batch constant.** Last on the list. The
   bench acceptance is ±1 %; drift does not produce "obviously wrong".

### Diagnose, in order

1. **Was the house on the inverter for the period in question?** Cross-check
   `grid_voltage` = 0.0 against the gaps. If the gaps line up with outages and the
   survey says modified sine, you are done — explain it. `meter_*_current` should have
   kept publishing right through; confirm it did, because that proves the meter was
   alive and choosing silence rather than being dead.
2. Is the number **negative**? → reversed CT (3) or wrong phase (6). If single-phase,
   it is (3).
3. Switch a **known nameplate load** and watch `meter_*_current`:
   * **~0 A with a 3 kW load running** → CT around both conductors, or not clicked
     shut, or on the wrong circuit. (2), (5), (4).
   * **About half of what the nameplate implies** → three-phase mismatch (6), or a
     half-closed clamp (5).
   * **Within ±10 % of nameplate** → the metering is fine; the complaint is about
     something else, usually tariff arithmetic or a comparison with the KSEB bill.
4. Check `meter_voltage` against a known-good measurement. More than a few volts out
   with the grid healthy → neutral reference (7).
5. Only now look at the calibration record for that serial (`calibration.md` §1.7) and
   whether it was batch-mean or individually calibrated.

### Fix

* Modified sine: explain, and quote a pure-sine inverter if energy metering is what
  the customer bought. **No software fix exists and none should.**
* CT around both conductors, reversed, half-closed, or on the wrong circuit: re-fit it.
  **Visit.** Arrow toward the load, one conductor only, clicked shut
  (`wiring-and-pinmap.md` §4.7).
* Phase mismatch: move the CT and the voltage tap onto the same phase. Visit.
* Neutral reference: re-terminate to the correct neutral bar. Visit.
* Calibration: field verification per `calibration.md` §1.8; if it fails by more than
  ±10 % against nameplate, the module goes back to the bench with its CT.

### Prevent

* **Commissioning check, mandatory, every install:** switch a known load, confirm
  current within ±3 % of a clamp meter, confirm power within ±10 % of nameplate,
  confirm the sign is positive, then switch everything off and confirm exactly 0.0 A
  and 0.0 W. It takes four minutes and it catches causes (2) through (7).
* Record the phase letter on the enclosure label for three-phase sites.
* Show the customer the `unavailable` gaps **as gaps**, labelled "running on inverter —
  measurement not possible", not as zeros. A zero is a lie; a labelled gap is an
  explanation.

---

## 7. "The light in the bedroom keeps coming on by itself" / "it thinks someone is in the empty room"

**Owns the fix:** device configuration (radar gates and thresholds), sometimes device
placement. Diagnosis remote, the fix is often remote too, occasionally a re-mount.

### The mechanism

mmWave passes through drywall, plywood and thin block. It does not pass through 9-inch
masonry. **Bleed-through happens when the partition is thin AND the node's configured
range reaches past it.** Both conditions are required, which means it is completely
reproducible and completely fixable — it is a configuration fault, not "radar being
radar". In the reference house, `bed1` and `bed2` share a THIN partition; that is the
case this section exists for.

### Likely causes, ranked

1. **Neighbouring-room bleed-through** through a thin partition, with the max gate set
   past the wall.
2. **A ceiling fan blade path in the beam.** Genuine motion, at a fixed distance,
   whenever the fan runs.
3. **AC discharge air moving a curtain.** Presence that correlates with the AC, not
   with people.
4. **Still threshold set too low** at a far gate during commissioning, so ambient noise
   crosses it.
5. **The absence delay is long** and the customer is seeing the tail of a real
   detection, not a false one.
6. **A hub rule that is not presence at all** — a schedule or a sunset rule that
   happens to fire at the same time each evening.
7. **A pet.** Real target, correctly detected.

### Diagnose, in order

1. Pull the presence history for the last 48 hours alongside **`mmwave_distance`** for
   each event. **Any presence event reporting a distance greater than the measured
   distance to the far wall is bleed by definition** — there is no floor out there to
   stand on. This one test separates (1) from everything else.
2. If the distances cluster in a tight 20–30 cm band, every time, at the same range:
   that is a wall, not a person. People move across gates.
3. Correlate the events with the ceiling fan relay and the AC state. Perfect
   correlation → (2) or (3).
4. Correlate with time of day and with the neighbouring room's own presence node, if
   there is one. Events that shadow the neighbour's presence → (1), confirmed.
5. Correlate with sunset and with schedules → (6), and the fault is a hub rule, not the
   sensor.
6. Read the node's configured `mmwave_max_distance_cm` and thresholds against the
   commissioning record. If there is no commissioning record, that is the finding:
   this node was never tuned.

### Fix

In this order; stop at the first that passes (full procedure: `calibration.md` §2.7).

1. **Reduce the max gate** below the partition:
   `max_gate = gate(partition_distance) − 1`, where `gate(d) = floor(d / 0.75)`.
   Config change, **remote**.
2. **Raise the thresholds at the partition gate** to observed bleed energy + 10, moving
   and still. Config change, **remote**.
3. **Re-aim or re-mount** so the partition is off-boresight, or so the far wall is
   masonry. **Visit.** This is the only real fix when the partition sits at the same
   range as a legitimate target — no threshold separates two targets at one distance.
4. Fan or AC in the beam: re-aim. **Visit.** Do not fix this with thresholds; a
   threshold high enough to ignore a spinning fan is high enough to ignore a breathing
   person.

**After any threshold change, re-run the stationary-hold test** (`calibration.md`
§2.8). Tuning out bleed by raising thresholds is exactly the change that makes the
node drop a person sitting still, and that failure — lights going off on someone
reading in bed — is worse than the one you just fixed. The configuration is only
accepted when one parameter set passes empty-room, bleed **and** still-hold together.

### Prevent

* Survey §9.1 records the partition type and what is behind every far wall, **before**
  the quote. A THIN partition with a person behind it is a known cost at survey time
  and an angry customer at commissioning time.
* Never commission a presence node without the full §2 procedure and a recorded
  parameter set with its baselines. An untuned node is not installed, it is just
  mounted.
* Default the max distance to the **room**, not to the sensor's capability. 6 m of
  range in a 3 m room is 3 m of other people's houses.

---

## 8. "The AC doesn't respond from the app"

**Owns the fix:** device (IR path) and hub (retry logic). Diagnosis remote, most fixes
on site.

### The mechanism

**IR is one-way and the AC never acknowledges.** If the beam is blocked, the command
is lost **silently** — the node believes it transmitted, because it did. The only way
to know whether the AC obeyed is to watch its **power draw** change, which is why the
hub runs a power-feedback retry loop, and why an AC on an unmetered circuit is an AC
whose failures cannot be diagnosed.

### Likely causes, ranked

1. **Line of sight blocked.** A wardrobe door left open, a new curtain, a picture
   moved, a plant grown. Seasonal and infuriating.
2. **Somebody used the handheld remote** and the AC's actual state has diverged from
   what the hub last commanded. The hub sends a state the AC is already in, and
   nothing visible happens.
3. **Wrong IR protocol** for that model — works partially (power toggles, setpoint
   does not).
4. **The AC's own mains isolator or MCB is off**, or the unit is in a fault/lockout
   state (compressor restart delay is typically 3 minutes).
5. **IR LED drive weak** or the emitter has been mounted behind the plate/inside the
   enclosure. Range collapses to a metre or so.
6. **The node's IR transmitter has failed** (transistor or LED).
7. **The AC circuit is unmetered**, so the hub cannot see the retry succeed and reports
   failure even when it worked.

### Diagnose, in order

1. Does the **handheld remote** work from the node's exact position? Stand there, point
   from there. If the remote fails from that spot, the node will too — it is geometry,
   not electronics. **This is the fastest test and it is free.**
2. Read `ir_last_received` on the presence node while the customer presses their
   handheld remote. A decode appearing → the node's receiver and the protocol
   identification are good, which also tells you the protocol name to check against
   the config.
3. Watch the **AC circuit's power draw** across a command:
   * Draw changes → the command landed. The complaint is about state display, cause
     (2). Hub layer.
   * No change → the command did not land. Continue.
4. Power the AC on with the handheld remote, then try the app. Works → the AC was off
   at the isolator, or in a restart delay. (4).
5. Test each function separately: power, mode, setpoint, fan. Power works and setpoint
   does not → wrong protocol variant, (3).
6. Hold a phone camera in front of the node's IR LED and send a command. Most phone
   cameras show the IR flash as a faint purple flicker. No flicker → transmitter dead,
   (6).

### Fix

* Blocked line of sight: move the node, or add a second IR emitter on a flying lead
  aimed at the indoor unit. **Visit.**
* Protocol wrong: capture a raw dump from the handheld remote via `ir_last_received`,
  identify the protocol, update the node's config. **Remote**, once the dump is in.
* State divergence: have the hub re-assert full state (power + mode + setpoint + fan)
  rather than deltas, and re-assert on a schedule. **Hub layer, remote.** Deltas
  against an unknown state are not recoverable; full-state commands are.
* Dead emitter: node swap. Visit.
* Unmetered AC circuit: quote a CT on that circuit. Without it there is no feedback
  loop, and every future AC ticket is guesswork.

### Prevent

* Survey §5.3 requires the installer to **stand at the proposed node position and test
  a remote from there**. Ten seconds at survey, one avoided visit later.
* Always send **full state**, never a delta. Always verify with a power-draw change.
* Meter the AC circuit wherever the customer buys AC control.
* Handover: *"The AC has no way to answer back. If somebody moves furniture in front
  of the sensor, the app will stop working for the AC and nothing else will change."*

---

## 9. "It sent me an alert saying somebody was in the house and nobody was"

**Owns the fix:** hub (the alerting rules live there) → device configuration. Almost
always remote. High emotional stakes — an NRI customer at 2 a.m. is not in a mood to
hear "sensor noise".

### Likely causes, ranked

1. **mmWave bleed-through** from a neighbour, a corridor, or the next room — §7,
   arriving through the alert path instead of the lighting path.
2. **A known person was not recognised as known.** The caretaker visited without
   tapping their NFC point; a family member's phone was not on WiFi (data saver, MAC
   randomisation, new phone).
3. **An arriving guest** who is genuinely unknown, correctly detected, and the
   customer did not expect the alert.
4. **A pet or a rodent.**
5. **A ceiling fan or curtain left running** in a "vacant" house, which is meant to be
   still — see §7 causes (2) and (3).
6. **A door or window reed sensor** disturbed by wind, or badly aligned so vibration
   opens the contact.
7. **The house was never actually armed/disarmed correctly** — the mode is wrong, and
   the alert is right for the mode it is in.

### Diagnose, in order

1. Pull every raw signal for the alert's timestamp **before reading the alert itself**:
   `mmwave_presence`, `mmwave_distance`, `mmwave_target_count`, `pir`, any reed
   contact, plus which room fired.
2. **mmWave presence with `pir` false is the signature of bleed-through.** PIR cannot
   see through any wall; mmWave can see through a thin one. A real person in the room
   trips both. Radar alone, at a distance beyond the far wall, is a wall.
3. Check the reported distance against the room's far-wall distance — the §7 test.
4. Check whether any known phone was on the WiFi in the preceding 10 minutes, and
   whether an NFC caretaker tap was logged. A caretaker visit that did not tap is a
   process failure, not a sensor failure.
5. Check the house mode at the time and when it last changed.
6. Check the time of day and the pattern. A single event at 03:00 in a vacant house is
   a different animal from twelve events a day at random hours — the latter is a sensor
   or configuration problem, not an intruder.

### Fix

* Bleed-through: §7's fix ladder. **Also require corroboration for an alert:** an
  intruder alert should need radar **plus** a second independent signal (PIR, a door
  contact, or motion in an adjacent room in a plausible sequence) before it wakes
  somebody at 2 a.m. A single radar target that never moves between rooms is a wall.
  **Hub layer, remote.**
* Unrecognised known person: enrol the phone; teach the caretaker to tap the NFC
  point; add a grace window after a known arrival. Hub layer, remote.
* Pet: raise the still threshold at floor-level gates, or exclude the low gates
  entirely if the node is ceiling-mounted. Config, remote.
* Fan/curtain in a vacant house: it should not be running; and the node should not be
  aimed at it. §7.
* Reed sensor: re-align the magnet, add a debounce. Visit for the magnet.
* Wrong mode: fix the arming rule and make the current mode obvious in the app.

### Prevent

* **Never alert on a single sensor.** Corroboration is the design rule, and it is what
  separates a security product from a motion sensor with a phone number.
* Every presence node that participates in alerting must have a completed §2 tuning
  record. No record, no alerting role.
* Give the customer a **one-tap "that was me / that was expected"** on every alert, and
  feed it back into tuning. A false alert the customer can dismiss meaningfully is a
  data point; one they can only ignore is the beginning of them ignoring all of them.
* Guardian sites: agree the caretaker's visit protocol in writing at handover, and put
  the NFC point where they cannot miss it — by the door they actually use.

---

## 10. "Nothing is working" / "I'm not getting any notifications"

*Also arrives as silence — nobody reports this one until something else fails.*

**Owns the fix:** hub, then cloud, then the customer's network. Diagnosis remote if
the tunnel is up; if it is not, that is the diagnosis.

### Likely causes, ranked

1. **Site power cut** and the hub is not on the inverter-backed rail, or its UPS
   battery is flat.
2. **The router is down or rebooted** and the hub has not re-established the tunnel.
3. **ISP outage.** Common in monsoon, and it takes the tunnel with it.
4. **Hub storage full** — logs and the recorder database grow until writes fail. The
   hub is up and answers pings and does nothing useful.
5. **Hub SD card / SSD failure.** The classic single-board-computer death, and it is
   usually preceded by weeks of read-only-filesystem errors nobody read.
6. **A failed update** left the hub in a bad state.
7. **Cloud-side tunnel or alerting outage.** Ours. Rare, and it affects many sites at
   once — check the fleet before you check the site.
8. **The customer changed the WiFi password** and the hub cannot associate. Happens
   more than anyone expects.

### Diagnose, in order

1. **Check the fleet first.** If many sites went dark at the same moment, it is ours
   (7) and this is an incident, not a ticket.
2. Is the tunnel up for this site? If yes, the hub is alive and reachable — go to
   step 5.
3. If the tunnel is down: ask the customer whether they have **internet on their
   phone over the house WiFi**. Working internet, dead tunnel → hub or its network
   config. No internet at all → ISP or router (2), (3).
4. Ask for the hub's **status LED / display** and whether its power light is on. Dark
   → power. That is (1).
5. Tunnel up: check hub uptime, **disk free**, database size, and the last successful
   backup. Disk above **90 %** is cause (4) whether or not it has failed yet.
6. Check filesystem errors in the hub log. Read-only remounts or I/O errors → storage
   failing, (5).
7. Check the last update and whether it completed.
8. With the hub up, confirm each node is connected over the native API — the devices
   themselves are usually fine and have been running their local reflexes the whole
   time.

### Fix

* Power: move the hub to the inverter-backed rail, or replace its UPS battery. Visit.
* Router/ISP: customer's ISP. Meanwhile, tell them plainly: **wall switches, the pump
  interlocks and the relay restore policy all still work.** The house is not
  uncontrolled, it is unobserved.
* Disk full: purge the recorder, set retention, cap the log. **Remote.** Then fix the
  root cause — usually a recorder writing every state change from every sensor.
* Storage failure: swap the medium and restore the latest config backup. Visit.
  Restore time is the reason backups are verified, not just taken.
* Failed update: roll back. Remote if the tunnel is up; on site if not.
* WiFi password changed: re-provision the hub, then check whether the **nodes** are
  also stranded — they will be, and every one of them needs the new credentials. This
  is a visit unless the old SSID can be restored temporarily, which is usually the
  faster fix: ask the customer to put the old SSID and password back for an hour.

### Prevent

* **Hub on the inverter-backed rail with its own small UPS, and the router with it.**
  Non-negotiable line item.
* Monitor the fleet for hubs that stop checking in, and alert **us**, not the customer.
  The customer should never be the monitoring system for the monitoring system.
* Alert at **80 %** disk, not at failure. Cap the recorder to the entities that matter
  at commissioning — every device publishes diagnostics, and not all of them need to
  be kept for a year.
* Nightly config backup off-site, and **restore-test one site per month**. An untested
  backup is a hope.
* Handover: *"If the internet goes down you lose the app from outside and you lose
  alerts. Everything inside the house keeps working — the switches, the geyser
  schedule, the pump protection. They run on the hub and on the devices, not on the
  internet."*

---

## 11. Before you escalate

Attach all of it. An escalation without these gets sent back and the customer waits
another day.

1. Device name, serial, firmware version, `uptime`, `boot_count`.
2. `wifi_signal` now and its trend over 24 hours.
3. `grid_voltage` and `grid_frequency` history covering the incident.
4. The last 50 world/hub events around the incident timestamp, with the timestamps in
   **IST**.
5. For metering: the calibration record for that serial, and the field-verification
   figures from `calibration.md` §1.8.
6. For presence: the node's tuned parameter set, its recorded baselines, and the
   `mmwave_distance` values for the events in question.
7. What the customer said, in their words, and what you have already told them.
8. **Which layer you believe owns it, and why.** If you cannot name a layer, say that
   explicitly — "I cannot localise this" is useful information and a guess is not.
