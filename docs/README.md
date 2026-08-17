# Veyviz — documentation index

Sixteen documents and this index, 8,594 lines. This page says which one answers your
question, in what order to read them, and which ones are safe to quote outside the
building.

The root [`../README.md`](../README.md) is the quickstart — clone to a passing test run,
what runs where, and what each `make` target proves. Start there if you have not run
anything yet. Start **here** if you have a specific question.

---

## Read this first, whoever you are

| Document | Lines | What it is |
|---|---|---|
| [`phase-7-review.md`](phase-7-review.md) | 767 | **The handover.** What exists, phase by phase, with numbers from an actual test run; whether `docker compose up`, `make sim` and `make hardware` do what they claim; **what is not proven**; the bench checklist for the first physical unit; and the decisions a human still owns. If you read one document, read this one. |
| [`architecture.md`](architecture.md) | 233 | The five layers, the five rules that do not bend, the failure each rule prevents, and the exact line of code that enforces it. Everything else in this directory is downstream of these rules. |

---

## By what you are about to do

### I am about to write code here

1. [`architecture.md`](architecture.md) — the five rules, and where each is enforced. A rule
   with no enforcement point is a wish.
2. [`simulation.md`](simulation.md) — writing a scenario: the full action and assertion
   reference, how to add a virtual device, and how to read a failure report. **If a
   behaviour cannot be exercised in `sim/`, it does not ship**, so this is the file that
   decides how most work starts.
3. The phase review for the tree you are touching (below).

### I am about to quote a job, or survey a house

1. [`install-survey.md`](install-survey.md) — the pre-quote site survey, filled in at the
   customer's house. It is also the document the hub commissions itself from, so a blank
   here becomes a missing entity later. Every blank left empty becomes a variation order.
2. [`wiring-and-pinmap.md`](wiring-and-pinmap.md) §4–§5 — enclosure widths, the neutral
   problem at the switch box, and the free DIN width the survey asks for.
3. [`phase-7-review.md`](phase-7-review.md) §6 — the commercial decisions that are still
   open. Two of them (the tariff figures, the non-scan accuracy) bear directly on what you
   can promise.

### I am about to build or sign off a board

1. [`wiring-and-pinmap.md`](wiring-and-pinmap.md) — pinouts, drivers, isolation, and the
   constraints that are constraints rather than preferences. §10 is the bench checklist
   that runs before the enclosure closes.
2. [`calibration.md`](calibration.md) — the bench procedure. Every step ends in a pass/fail
   number. **§1.0 first**, always: it is the difference between a bench pass that means
   something and one that certifies a factor-of-two error.
3. [`phase-7-review.md`](phase-7-review.md) §5 — every `(TCB)` number from those two
   documents plus the compile and reachability items, gathered into one ordered list.
4. [`phase-2-review.md`](phase-2-review.md) §6 — the same items with the firmware's
   reasoning attached.

### I am deciding how the boards get designed

[`atopile-evaluation.md`](atopile-evaluation.md) — whether the five board types should be
drawn in KiCad or written in a hardware description language. §5 is the recommendation
(pilot on the presence node, KiCad for the first mains board); §6 says what the evaluation
did not do. The reusable conclusion, independent of the tool: the pin map should be data
that `tools/` reads, not 801 lines of prose that nothing checks.

### I am about to switch a site from simulated to real

1. [`hardware-switch.md`](hardware-switch.md) — what the switch actually is (one
   configuration key), what the seven preflight checks prove, what they cannot, and **§6:
   first contact with real hardware, in the safe order.** Read §5 before believing anything
   the tool prints.
2. [`phase-7-review.md`](phase-7-review.md) §3.3 and §4.2 — the preflight's real output on
   this checkout, and the list of things no test in this repository can settle.

### I am on the phone to a customer whose house is misbehaving

[`runbook.md`](runbook.md) — ten failures ranked by how often this architecture will
actually produce them. Each gives the symptom **as the customer says it**, causes ranked by
probability, diagnosis in order, the fix, and how to stop it recurring. §0.2 first: a
`wifi_signal` worse than −75 dBm is a radio problem wearing a costume, and no amount of
retrying fixes it.

### I am deciding whether to fund the next phase

[`phase-7-review.md`](phase-7-review.md), then the phase review for whatever you are
funding. The phase reviews are written *after* each phase against the files that exist, and
each one carries a section on what was **not** built and why — which is the part that
carries information.

---

## The phase reviews

Each is an account written after the work, against the files that exist, not the plan.

| Document | Covers | The section to read if you read one |
|---|---|---|
| [`phase-1-review.md`](phase-1-review.md) | Simulator: the virtual house, the devices, the harness | §2.1 — how the mutation check found a scenario that passed with the safety policy deleted |
| [`phase-2-review.md`](phase-2-review.md) | Firmware: 7 ESPHome configs, 5 device types | §6 — every number the firmware assumes and cannot check |
| *(no phase-3 review)* | Hub | The hub's account of itself is its 757 tests and the four scenarios it turns green |
| [`phase-4-review.md`](phase-4-review.md) | Cloud: multi-tenant, PostgreSQL RLS | §2 — the isolation model, and why the details are the whole of it. §7 names the one scope item that was not built |
| [`phase-5-review.md`](phase-5-review.md) | App: three shells over one connection layer | §0 — three things that were passing every check and were completely inert |
| [`phase-6-review.md`](phase-6-review.md) | Edge vision: the retail rule set | **§0 — the accuracy numbers are from synthetic fixtures.** Read it before quoting any figure from that tree |
| [`phase-7-review.md`](phase-7-review.md) | Tooling, and the whole-project handover | §4 — what is not proven |

---

## The reference documents

| Document | Lines | What it is | Status of its contents |
|---|---|---|---|
| [`architecture.md`](architecture.md) | 233 | Layers, rules, enforcement points | Enforced by `make lint`, `make test`, `make sim` |
| [`simulation.md`](simulation.md) | 471 | Scenario authoring, action and assertion reference | Matches the code; the scenarios are the specification |
| [`install-survey.md`](install-survey.md) | 655 | Pre-quote site survey, and the hub's commissioning input | A form. Fill it in, do not read it |
| [`wiring-and-pinmap.md`](wiring-and-pinmap.md) | 801 | Board pinouts, drivers, enclosures, bench checklist | Rewritten against the firmware that exists. **9 `(TCB)` numbers** await a bench unit (plus the marker's own definition) |
| [`calibration.md`](calibration.md) | 689 | Bench and commissioning procedure, every step a number | **7 `(TCB)` numbers.** No board has run any of it |
| [`runbook.md`](runbook.md) | 841 | Field failure runbook | **2 `(TCB)` numbers.** No field has produced any of these failures yet |
| [`esphome-fidelity.md`](esphome-fidelity.md) | 831 | Audit of the simulated native API against real ESPHome | Verified against ESPHome's **GitHub source**, not its docs site (403 from this environment). An argument, not a measurement |
| [`hardware-switch.md`](hardware-switch.md) | 386 | Simulated → real, and what the preflight can and cannot prove | §5 splits proven from not-proven. Both staleness notes `phase-7-review.md` §3.3 raised are now fixed: §2.3 describes the `make hardware` target as it is (`status` by default, `ARGS=enable` to switch), and §3.1/§7 record the `db.hold1` warning as closed |
| [`kseb-tariff.md`](kseb-tariff.md) | 795 | Kerala LT-1A tariff structure, slabs, the cliff, ToD, solar | **Secondary-sourced and graded A/B/C.** §0 first, §11 before any rupee reaches a customer |
| [`atopile-evaluation.md`](atopile-evaluation.md) | 266 | Code-defined hardware against the five board types: what it would buy us, what it would not, and the staged recommendation | **An assessment, not a trial.** Nothing was built and the package registry was unreachable — §6 lists what that leaves assumed |

---

## Three things not to quote outside the building

Written here because each is a plausible mistake, not a hypothetical one.

1. **`precision 1.00` from the vision suite.** Coloured rectangles on a grey background,
   found by a colour search. `phase-6-review.md` §0. Presented as a benchmark it is worse
   than shipping no benchmark, because it ends the conversation that has to happen instead.
2. **Any rupee figure from `kseb-tariff.md`.** Every number in it came from a
   bill-calculator website, because every primary source was blocked. The structure is
   sound; several rates are not confirmed and the fixed charges are deliberately absent
   from the engine. §0 and §11.
3. **Anything about hardware.** No board has been compiled, flashed, powered or measured.
   `phase-7-review.md` §4.1 and §4.2 give the full list of what that invalidates.
