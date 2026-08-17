# Veyviz — atopile evaluation

**What this document is.** An assessment of [atopile](https://github.com/atopile/atopile)
against the hardware Veyviz has to build, written for the person deciding how the five
board types get designed. It says what atopile would genuinely do for this repository,
what it would not, and what it costs — and it ends with a recommendation that is narrower
than "adopt it" and narrower than "don't".

**Date of record:** 2026-08-17. Assessed against atopile 0.16 (MIT, pre-1.0), the
repository at commit `2a43bba`, and the open hardware items in
[`phase-7-review.md`](phase-7-review.md) §6.

**The one-paragraph version.** atopile is a real tool that solves a real problem we have,
and it is not a way to build this product — it is a way to build the schematics for five
boards, which is one unbuilt layer of a product that is otherwise seven phases deep in
software. It is strongest exactly where our pain is: the same ESP32-C3 core repeated five
times, a pin map that is currently prose, and divider constants that live in
`tools/calibrate.py` with no schematic on the other end of them. It is weakest exactly
where our risk is: mains layout, creepage and clearance, non-isolated topology and Indian
procurement — none of which it touches. **Recommendation: pilot it on the presence node,
keep KiCad as the source of truth for the first mains board, and adopt the idea behind it
— a machine-checkable pin map — whether or not we adopt the language.**

---

## 1. What atopile actually is

A language (`.ato`), a compiler, and a toolchain. You describe a circuit as modules with
typed interfaces, state the intent as equations with units and tolerances, and the compiler
resolves it into a netlist, selects the discrete components that satisfy your constraints,
and drives a KiCad project for layout.

| Property | Value | Why it matters here |
|---|---|---|
| Licence | MIT | Passes `make licence` trivially. It is a build-time tool, never a runtime dependency — it would not enter a shipped tree at all |
| Maturity | 0.16, pre-1.0. 0.14 was a "complete core rewrite" | Breaking changes are likely across the life of one board revision |
| Activity | High. Multiple commits per week through 2026, ~3.6k stars | Not abandonware. Also not a stable substrate |
| Output | Netlist, BOM, fab outputs, KiCad layout integration | The fab relationship is unchanged: the CM still gets gerbers and a CPL out of KiCad |
| Parts | Parametric picking from an LCSC/JLCPCB-shaped catalogue; a package registry at packages.atopile.io | See §4.3. This is the part that fits us worst |
| Layout | **Manual, in KiCad.** Autolayout exists in fragments and is not exposed | See §4.1. This is the part that fits us worst *and* matters most |

The public criticism of it, which is fair and which we should assume applies to us, is a
thin component library and few real circuit examples. Everything we would build with it,
we would first have to teach it.

---

## 2. What we would actually be pointing it at

Nothing in this repository is a board. `firmware/` is seven ESPHome YAML files across five
device types; `docs/wiring-and-pinmap.md` is 801 lines of constraint written in prose; and
`phase-7-review.md` §4.2 records that no board has been compiled, flashed, powered or
measured. The hardware layer is entirely unbuilt, which is why this question is being asked
now rather than later.

The five device types, and what each one is electrically:

| Device type | Mains? | The interesting content |
|---|---|---|
| Presence node | No — 3.3 V only | ESP32-C3-MINI-1, LD2410C/LD2412 on a UART, SR501 |
| Switch module | **Yes, non-isolated** | 74HC595 → ULN2803 → 8 latching relay coil lines, 74HC165 reading 8 wall inputs, one BL0940, HLK-PM01/03 |
| DB module | **Yes, non-isolated** | Two BL0940s, contactor drive, ESP32-C3-MINI-1U with a u.FL pigtail out of the enclosure |
| Tank / pump | Partly | JSN-SR04T (a 5 V part), pump contactor |
| Gate | Partly | SPI on the reclaimed UART0 pins, Wiegand reader |

Two things follow from that table. Four of the five are the same digital core — module,
power, the strapping network, the USB pads, the status LED — instantiated five times. And
three of the five are non-isolated mains boards whose common is bonded to neutral.

The first fact is the case for atopile. The second is the case against relying on it.

---

## 3. Where it earns its place

### 3.1 The core is written once instead of five times

`wiring-and-pinmap.md` §1 spends its length on a pin budget that is identical on every
node: eight freely usable GPIOs, GPIO2 refused outright with a pull-up and no other
connection, GPIO8 driving the status LED active-high with no external pull, GPIO9 carrying
the BOOT network with a 10 kΩ pull-down and a 100 nF cap, GPIO18/19 on the programming pads,
GPIO11–17 not existing.

That is one `.ato` module. Five instantiations, and any correction to the BOOT network is a
one-line change that reaches every board — rather than five schematic edits and a review
that has to notice the one that was missed. §1.1.1 of the pin map exists because exactly
that class of error already happened once, in prose, and had to be corrected after the fact.

### 3.2 It turns the pin map into a gate

This is the strongest argument, and it is an argument about our culture rather than about
electronics. This repository's discipline is that **a rule with no enforcement point is a
wish** (`architecture.md`). We already gate the firmware — `make lint-firmware` validates
the ESPHome configs and `make entity-diff` diffs firmware against the simulator. We have no
gate at all on the board, because there is no board to gate.

In `.ato` these become assertions the compiler refuses to build past:

- no net reaches GPIO11–GPIO17, and specifically **not GPIO11** — the pin map's §1.1 notes
  that ESPHome *silently accepts* `pin: GPIO11`, compiles, passes CI, and fails only with a
  board in front of you. A board-side assertion catches what the firmware toolchain cannot;
- GPIO2 has a 10 kΩ pull-up to 3V3 and exactly one connection;
- GPIO8's LED is anode-to-pin, no external pull;
- the 595's `OE` is driven and pulled up — which is open item **#5** in `phase-7-review.md`
  §6, marked *"must be closed before the first production board"*, and is precisely the
  shape of defect an assertion closes permanently rather than by remembering.

And the version of this that does not exist anywhere yet: a check that the board's net names
and the device's `firmware/devices/*.yaml` agree. We built `entity-diff` to stop firmware and
simulator drifting apart. The same tool pointed at a netlist would stop firmware and *board*
drifting apart, which is the more expensive drift because it is discovered with copper.

### 3.3 It closes the loop under `tools/calibrate.py`

`check_schematic_constants()` validates `shunt_mohm`, `r1_kohm`, `r2_kohm` against the
BL0940 reference design, and runs before any measurement is taken — because a calibration
against a wrong divider certifies a factor-of-two error. Today those constants are Python
arguments with nothing on the other end. Nothing checks that the board being calibrated was
built to the numbers being checked against.

In atopile the divider is an equation with a tolerance, the compiler picks E96 parts that
satisfy it, and the values come out of the design rather than being transcribed into it.
One source of truth for three numbers that currently exist in two places and are compared by
hand.

### 3.4 Hardware review becomes review

A `.ato` diff is readable in a pull request by the same people and the same CI that review
everything else here. Given that this project's stated rule is *"where the firmware and this
document disagree, the firmware is right and this document is a bug"* — a text board design
lets the pin map be **generated** rather than maintained, and retires that entire class of
bug rather than continuing to find instances of it.

---

## 4. Where it does not help, and three of these are serious

### 4.1 Layout is still yours, and layout is the hard part here

atopile hands off a netlist. Routing, placement, stackup and clearance are manual KiCad. For
a normal 3.3 V board that is an acceptable division of labour. For ours it means the
compiler helps with the half that was never dangerous:

- creepage and clearance between mains and the neutral-referenced logic;
- the BL0940 sense reference and shunt return geometry, which decides whether the metering
  is trustworthy at all;
- the 6 mm antenna keep-out with no copper, no metal plate screw and no mains conductor
  under it (§3.1 of the pin map);
- DIN enclosure fit — open item **#3**, 4M against 6M, which changes the survey and
  therefore the quote.

None of that is expressible in `.ato`. It lives in KiCad net classes and DRC, and in the
judgement of whoever does the mains layout. **atopile does not reduce the amount of
qualified hardware engineering this product needs by one hour.**

### 4.2 It has no opinion about mains safety

The pin map opens with five safety rules — every board non-isolated, common bonded to
neutral, never a USB cable on an energised board, board common is not earth, an
inverter-backed DB stays live with the mains off. atopile will not enforce any of them, will
not warn about a non-isolated topology, and has no model of IEC spacing. It is a netlist
compiler, and the failure mode it cannot catch is the one that hurts the electrician.

### 4.3 Its part picking points at the wrong continent

The picker is built on an LCSC/JLCPCB-shaped catalogue. Veyviz is a Kerala product; the
supply question is Indian availability, BIS, and import duty at volume. A compiler that
happily selects a part with good Shenzhen stock and no Indian channel is not doing us a
favour — it is making a procurement decision in a file nobody reviews for procurement.

And the parts that actually characterise our boards are not pickable in any case. BL0940,
LD2410C, HLK-PM01/03 and JSN-SR04T are specific chosen parts — several of them modules
needing custom footprints — that we would author ourselves and pin by MPN. Parametric
picking buys us passives. Passives are not where our BOM risk is.

### 4.4 Pre-1.0, against a five-year product

0.14 was a complete core rewrite. We are now at 0.16 with weekly commits. A board revision
has a life measured in years and a certification story attached to it; the toolchain that
produced it should be boring. Adding a fast-moving pre-1.0 compiler to the critical path of
a mains product is a dependency we cannot gate — and this repository does not otherwise
carry any dependency it cannot gate.

### 4.5 It is not on the critical path

`phase-7-review.md` §6 lists eighteen open decisions. Five are hardware, and every one of
them is a **choice**: shunt or internal CT, HLK-PM01 or PM03, 4M or 6M, LD2410C or LD2412,
and the 595's `oe_pin`. atopile closes none of them. It is a tool for expressing a decision
already made.

The actual next step, from §5 of that review, is Stage 0 of the bench checklist: run
`esphome compile` for all seven devices, which has never been done, and get one physical
board in front of a person. A design language moves neither.

---

## 5. The recommendation

**Is atopile the best way to build our product?** The question does not quite parse, and the
reframing matters more than the answer. The product is five layers and about 2,100 tests
deep; atopile addresses none of them. It addresses the schematics for five boards that do
not yet exist. The honest question is *"should the board layer be atopile or KiCad-native?"*
— and the answer is a staged one.

### Do this

1. **Pilot on the presence node.** It is the only board with no mains on it: ESP32-C3, an
   LD2410 on a UART, an SR501, a 3.3 V rail. Time-box it to a week. The pilot passes if two
   things are true — the netlist matches what an engineer would have drawn, and a
   deliberately broken pin map (put a net on GPIO11) is caught by an assertion at build
   time. The second is the whole point; the first is table stakes.
2. **Keep KiCad as the source of truth for the first mains board.** Time-to-first-board is
   the priority, the switch and DB modules are where the risk is, and the fastest route to
   one is a schematic drawn by whoever we are paying to do the mains layout. Do not make
   that person learn a language to draw us a board revision we need this quarter.
3. **Build the shared core module regardless.** Even used only as a generator for the
   digital section, the ESP32-C3 core is written five times either way. Writing it once is
   worth having whichever tool draws the rest.
4. **Extend to the switch module at revision B, not revision A.** By then the first board
   has been to the bench, the nine `(TCB)` numbers are closed, and the design is being
   maintained rather than invented — which is the phase where atopile's advantage compounds
   and its instability costs least.

### Do this whether or not we adopt it

The most valuable idea in atopile is not the compiler. It is that the pin map should be
data rather than prose. `docs/wiring-and-pinmap.md` is 801 lines of constraint that no tool
reads, and `phase-7-review.md` keeps finding defects that are exactly doc-drift: §3.2's
`make hardware` claim, the three corrections at the head of the pin map, the `db.hold1`
warning that moved mid-review.

**One YAML file — per device type, per pin, the net and the rule — that
`tools/firmware_validator.py` checks the firmware against and from which the pin map's
tables are generated, retires that whole class of defect at a fraction of the cost of
adopting a hardware language.** It is a few days of work in a repository that already has
the linter, the validator and the entity-diff to hang it on. atopile is one route to it. It
is not the only route, and it is the route that also brings a pre-1.0 compiler with it.

### Do not do this

Do not let a code-first hardware toolchain create the impression that the hardware phase is
now cheaper or shorter than it is. Nothing in this repository has met a board.
`phase-7-review.md` §4.2 is the honest statement of that, and it is unchanged by anything in
this document.

---

## 6. What this evaluation did not do

Named here rather than left to be assumed:

- **Nothing was built.** No `.ato` was written, no netlist generated, no toolchain
  installed. This is an assessment from atopile's source, README, release history and
  public reception — not a trial. §5.1 is the trial, and it has not been run.
- **The package registry was not browsed.** packages.atopile.io is blocked from this
  environment. Whether ESP32-C3-MINI-1, 74HC595/165 or ULN2803 have usable packages is
  therefore assumed, not verified — and BL0940, LD2410C and HLK-PM01 are assumed absent on
  the strength of their obscurity. **Check this before the pilot**; it changes the pilot's
  cost, not its conclusion.
- **The docs site was not read.** docs.atopile.io is likewise blocked. Claims about layout
  integration and part picking come from the README, the source tree and secondary
  reporting, graded the same way `kseb-tariff.md` grades its own sources: structurally
  sound, individually unconfirmed.
- **No Indian procurement was checked.** §4.3 asserts that the picker's catalogue is the
  wrong continent for us. That is an argument from what the picker is, not a survey of what
  is actually buyable in Ernakulam at 500 units.
