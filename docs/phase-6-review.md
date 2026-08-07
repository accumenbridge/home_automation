# Phase 6 — Edge Vision Rule Set: Review

**What this document is.** An honest accounting of the retail rule set built on top of the
Phase 6 vision skeleton: what it does, what the accuracy figures in `test_accuracy.py`
are and are not, the design decisions that were made to keep it from accusing innocent
people, and the exact list of things that must be measured on real store footage before
any of it is sold.

**Status at the time of writing:**

```
227 tests passing across edge-vision/tests   (9.5 s, no GPU, no weights, no network)
  74  test_nonscan.py    -- non-scan mechanism, tuning, clipping
  40  test_accuracy.py   -- precision/recall vs labelled synthetic fixtures
 113  test_pipeline.py + test_licence.py (pre-existing, unchanged)
```

---

## 0. THE ACCURACY NUMBERS ARE FROM SYNTHETIC FIXTURES

Read this section before quoting anything from this repository.

`edge-vision/tests/test_accuracy.py` prints:

```
NON-SCAN, SCORED PER BASKET AGAINST HAND-WRITTEN LABELS
  till_lane_clean          tp=0 fp=0 fn=0 precision=1.000 recall=1.000
  till_lane_nonscan        tp=3 fp=0 fn=1 precision=1.000 recall=0.750
  till_lane_clock_skew     tp=1 fp=0 fn=0 precision=1.000 recall=1.000
  till_lane_stream_gap     tp=0 fp=0 fn=0 precision=1.000 recall=1.000
  ALL FIXTURES             tp=4 fp=0 fn=1 precision=1.000 recall=0.800
```

**Those frames are coloured rectangles on a grey background.** They are drawn by
`tests/fixtures/render.py` and found again by a colour search in
`tests/fixtures/detector.py`. There is no model, no camera, no shop, no lighting, no
motion blur, no hand, no trolley and no person anywhere in that measurement. Real video
and real weights could not be obtained in this environment, so the alternative was no
measurement at all — and the fixtures were built deliberately as the honest version of
"we cannot measure the model yet".

### What these figures do prove

The fixtures render pixels and then find them, so the numbers are produced by the real
pipeline — `CameraPipeline`, `IoUTracker`, the real `RuleEngine`, the real correlator —
running end to end on detections that arrive with occlusion, dropout, stream gaps and
spurious blobs in them. The ground truth is written by hand into the scene JSON *before*
the pipeline is run over it, and `test_accuracy.py` cross-checks the hand-written labels
against the scene's own object list, so a fixture cannot describe a scene it does not
contain. Concretely, they prove:

- item passes are counted once each, in one direction, across a wobble on the line, a
  spurious two-frame blob and a partial occlusion;
- basket boundaries are computed correctly when the fifteen-second bagging tail overlaps
  the next customer;
- a four-second offset between the till's clock and the box's is measured and corrected,
  and switching that correction off turns the same honest shop into three false
  accusations out of four baskets;
- an item the camera could barely see is dropped rather than used as evidence;
- rupee figures carry their basis and are never zero-for-unknown;
- every incident arrives with a five-second clip that actually contains the pass;
- footfall, queue, shelf-gap, PPE and after-hours rules produce exactly the counts the
  hand-written labels say, and their control cases (the same scene with the mechanism
  switched off) produce different, worse answers.

### What these figures do not prove — at all

- **Nothing about detection.** Whether an RF-DETR checkpoint finds an item on a real
  belt at 640×360, in a Kerala shop's lighting, with a hand over it, is completely
  unmeasured. `precision=1.000` above is a statement about the correlator, not the model.
- **Nothing about the real false-positive rate.** The number a shop owner cares about is
  "how often will this accuse one of my staff wrongly", and this repository cannot answer
  it. The synthetic detector has no false positives except the ones the fixtures paint in
  deliberately; a real detector's confusion between a hand, a bag and a packet is the
  dominant error term and it is not modelled here.
- **Nothing about throughput.** No latency, no fps, no thermals on an RK3588.
- **Nothing about a busy counter.** Two lanes in one frame, a customer reaching across,
  items stacked on each other, a trolley parked over the line — none of it is in a
  fixture.

**Do not put `precision 1.00` on a slide.** An accuracy claim from synthetic fixtures,
presented as a real benchmark, is worse than shipping no benchmark: it ends the
conversation that has to happen instead, and the first customer discovers the truth by
having a cashier accused.

### What must be re-measured on real store footage

Before this feature is sold to anybody. In priority order:

1. **A labelled corpus.** At least 500 real baskets from at least three shops, recorded
   at the resolution and frame rate the box will actually run, with a POS export covering
   the same period. Each basket labelled by a person watching the footage: items on the
   belt, items rung, and for every mismatch a written reason. This is the artefact the
   whole feature's credibility rests on and it does not exist yet.
2. **Item-pass detection recall and precision on that corpus**, per shop, separately for
   busy and quiet periods. The rule set is only as good as this number.
3. **Basket-level precision on that corpus, per shop.** Target it before agreeing any
   commercial terms. If it is not at least 0.95 with the review workflow in front of it,
   the product is not ready to name anybody, and `advisory_only` should stay on.
4. **The false-positive taxonomy.** Every false incident in the corpus classified by
   cause: clock, occlusion, double count, customer's own item, POS export gap, two lanes
   in one frame. That table decides which of these mechanisms needs work next; guessing
   at it from here would be guessing.
5. **The real distribution of till-vs-box clock offset**, measured over a week at several
   sites, including how much it drifts within a day. `max_skew_s = 5.0` and
   `ALIGN_TOLERANCE_S = 0.4` are design values chosen against the fixtures.
6. **The correlation window itself.** 3.0 s is inherited from the app's default and from
   reasoning about clock drift, not from data. Sweep it over the corpus and plot
   precision against recall; that curve is the thing the whole product's tuning advice
   should be built on, and it is the single most valuable measurement on this list after
   the corpus itself.
7. **Detector confidence calibration.** `min_confidence = 0.55` is meaningless until a
   real model's score distribution on real items is known. The fixture detector's
   "confidence" is a blob-area ratio and transfers nothing.
8. **Clip usefulness.** Show fifty real five-second clips to a shop manager and count how
   many let them decide without asking for more. `clip_pre_s`/`clip_post_s` should be set
   from that, not from a guess.
9. **PPE, shelf-gap and face models.** None of the three exists. Shelf gaps need a
   gap/void classifier that is not in RF-DETR's COCO classes; attendance needs face
   detection, alignment, an embedding model and a per-site gallery of consenting staff,
   plus a legal review of holding biometric data. Both are stated as plugs in the code
   rather than implied to work.

---

## 1. What is built

All of it lives under `edge-vision/pipeline/rules/`.

| Module | What it is |
|---|---|
| `nonscan.py` | The till camera correlated against the POS transaction log. Scan-line rule, basket assignment, clock-skew calibration, pairing, pricing, incidents. |
| `retail.py` | Footfall, queue length, shelf gaps, PPE, after-hours intrusion, attendance by face. |
| `tuning.py` | Per-site settings, versioned, with the false-accusation trade-off enforced in validation. |
| `clipping.py` | The retrospective five-second cut. |
| `kinds.py` | The event vocabulary the retail rules add. |
| `tuning.example.yaml` | Two worked sites: one still in advisory, one signed off. |

Fixtures are under `edge-vision/tests/fixtures/`: a deterministic renderer, a detector
that reads the rendered pixels, seven scenes with hand-written ground truth, and a
scripted identity matcher standing in for the face gallery.

### 1.1 A note on the package layout

`pipeline/rules.py` already existed and held `ZoneRule`, `LineRule` and `RuleEngine`;
`pipeline/build.py` and `pipeline/pipeline.py` import from it. A package named `rules`
shadows a module named `rules.py`, and CPython resolves the package first — so simply
creating this directory would have broken both importers.

`pipeline/rules/__init__.py` therefore loads the old module **by path**, publishes it as
`pipeline.rules._legacy`, and re-exports everything it declares. Every existing import
keeps working unchanged, and the file itself was not touched (a second workflow owns it
this week). `test_nonscan.py::test_rules_package_still_exports_the_original_module`
guards it.

**This is a seam, not a home.** When the two workflows land, `rules.py` should move to
`pipeline/rules/zones.py` and the shim should go. That is the first item in §5.

---

## 2. Non-scan detection

### 2.1 The algorithm

A camera over the till emits one `ItemPass` per object crossing the scan line in the
counted direction. A till exports one `PosBasket` per customer with one `PosLineItem` per
scan. Passes are assigned to the basket whose window they fall in, then paired to that
basket's scannable lines by nearest time within `correlation_window_s`, greedily,
cheapest pair first, **each side consumed once**. Passes with no line left to pair with
are the non-scans.

The one-to-one consumption is the whole algorithm. A "was there a scan near this pass"
test lets one beep excuse three items, and a cashier sweeping three items past the
scanner while beeping one is exactly the fraud this is sold to catch.

The pairing and the incident-id derivation are deliberately identical to
`app/src/business/correlate.ts`, down to using FNV-1a 64 rather than SHA-256 for the id,
so the same basket judged on the box and in the app de-duplicates instead of appearing as
two accusations. `test_nonscan.py` pins FNV-1a against its published vectors.

### 2.2 Three defects found while building the fixtures

These are recorded because each one produced a confident, self-consistent, wrong answer,
and each one is the shape of bug that would have shipped.

**The bagging tail eats the next customer.** `basket_tail_s` is fifteen seconds because
bagging continues after the last beep. At a busy counter the gap between baskets is two.
Without lookahead the first basket was credited with the next three customers' items and
reported as a shoplifting — with correct arithmetic throughout. Fixed by holding each
basket until the next one's opening time is known and clipping the tail there, which
means an incident is reported one basket late. `NonScanTuning.validate()` therefore
checks `clip_buffer_s` against the tail, because the footage has to still exist when the
decision arrives.

**Estimating clock skew from basket membership is circular.** The first design learned
the till-vs-box offset from baskets whose counts agreed. That works only when the offset
is smaller than the gap between baskets. On `till_lane_clock_skew` (a 4 s offset, 2 s
gaps) it put passes in the *wrong basket*, the wrong basket produced a clean-looking
pairing, and the pairing "confirmed" an offset of −4.95 s that had never existed. Fixed
by calibrating first, from the two raw time series and no membership at all: slide the
pass stream against the line stream and take the alignment that lines up the most events.
The peak must be strictly better than every alignment more than a second away, or the
till is reported uncalibrated and **nothing is judged**.

**A sub-second reset defeats the shelf-gap occlusion handling.** The persist timer was
reset in the 0.3 s between a shopper stepping in front of the shelf and their track being
confirmed — during which the gap is already hidden and the occlusion check has not yet
started. The measured effect on `shelf_aisle` was a gap reported three seconds late; on a
busy aisle it is a gap never reported at all, and the busy aisle is the one that matters.
Fixed with `vanish_grace_s`, and by restarting the absence clock when the *occlusion*
ends rather than when the gap was last seen.

### 2.3 Everything it refuses to judge

Each of these is a case where the arithmetic would happily produce a number and the number
would be a false accusation. All are reported as `NON_SCAN_UNJUDGED` with a written
reason, never swallowed and never turned into an incident.

| Refusal | Why |
|---|---|
| No POS export covering the passes | A till the box sees one half of is a missing integration, not a shop full of thieves. |
| A stream gap in the basket window | Frames are missing, so the count is unreliable in both directions; a track re-acquired on the near side after a gap can cross twice. |
| Clock not yet calibrated | Correlating against a clock nobody has measured is guessing, and at a till whose PC is seconds out the guess accuses every basket in the shop. |
| Clocks further apart than `max_skew_s` | Not correlatable at all. A site fault with a site fix (NTP on the till), not a matching-window problem. |
| A basket with no scannable lines | A till that was not logged in, or a voided-off basket. |
| Unmatched count inside `tolerance_items` | Site-configurable, default 0 — see §3. |
| Passes below `min_confidence` | Counted and reported as a tuning signal; never used as evidence. |

And two things it refuses to *say*:

- **A rupee figure it cannot defend.** `rupees` is `None` with basis `unpriced`, never
  `0`. Order of preference: `pos_exact` (the unmatched pass lines up with a *voided* line
  — the till knows exactly what that item cost), then `basket_mean`, then `site_median`,
  then nothing. This is Rule 3 from `docs/architecture.md` applied to money.
- **A name, at a site that has not been tuned.** See §3.

---

## 3. The parameter that decides everything, and the trade-off around it

`NonScanTuning.correlation_window_s` — how far apart a camera pass and its till scan may
be and still be believed to be the same item.

* **Too tight** and ordinary clock drift between the till PC and an RK3588 with no RTC
  becomes a "non-scan": the item *was* rung, half a second outside the window, and the
  report names a cashier who did nothing. This is the failure that cannot be walked back.
  The accusation has already been read.
* **Too wide** and one scan absorbs several passes around it, so the sweethearting the
  product is sold to catch is quietly absorbed. Nobody complains; the product just does
  not work, and the shop cancels at renewal because "it never found anything".

There is no setting that is safe in both directions. The code makes that explicit rather
than picking a number and hiding it:

- default **3.0 s**, deliberately on the *generous* (fewer accusations, fewer catches)
  side — and see §0 item 6: this number has never been swept against real data;
- below **1.0 s** and above **15.0 s** the config is **refused at load**, with the reason
  and with the advice to fix the till's NTP rather than narrow the window;
- `tolerance_items` defaults to **0**, not 1. A tolerance of one hides a cashier passing
  exactly one item per basket, which is the commonest shape sweethearting takes — so the
  setting that looks like caution is the setting that turns the feature off. The
  protection against a shopper's own phone on the belt is scan-zone geometry, advisory
  mode and human review, not a blanket amnesty on the first item;
- every incident records the `revision` and `fingerprint` of the tuning that produced it,
  so a disputed report can be replayed against the settings of the day rather than
  today's.

### 3.1 A new site accuses nobody

`advisory_only` defaults to **True** and `attribute_to_cashier` to **False**, and setting
both at once is a load error. A new site therefore produces incidents into the local
journal — a real feed to set thresholds against — with no name attached to any of them.
Coming out of advisory is an explicit edit that requires a written note; the shipped
`tuning.example.yaml` shows both states, and the tuned site's note records how many
incidents were reviewed and that the owner was briefed in writing that a confirmed
incident names a person.

`TuningStore.advisory_sites()` is the fleet's tuning backlog, in one call.

### 3.2 Versioning that bites

Two things are versioned and they are kept apart.

`schema_version` is the shape of the file, migrated forward by `migrate_raw()` — code with
tests, not a note telling an installer to hand-edit a file on hardware in another
district. The v1 → v2 step converts `match_window_ms` to seconds and puts the site
**back into advisory**, because v1 had no advisory concept and nobody has reviewed that
site's feed under the new matching.

`revision` + `fingerprint` are the content. The fingerprint is a SHA-256 over the
behavioural fields only — not the note, not the author, not the timestamp — and it is
stored in the file. `TuningStore.load()` recomputes it and **refuses a file whose
behaviour changed without being re-stamped**, naming the site. That turns "please bump
the revision when you change a threshold" from a request into a load error.

The invariant that keeps the two apart: adding or renaming a behavioural field changes
every fingerprint, so it is a `schema_version` bump and the migration must drop the
recorded fingerprint. Skip that and a software update refuses to load every deployed
site's file for a reason that is nobody's fault.

---

## 4. The rest of the rule set

Each rule states the case it deliberately refuses to judge; that is the part worth
reviewing.

| Rule | What it reports | What it refuses |
|---|---|---|
| **Footfall** (`FootfallRule`) | Directed in/out crossings, running occupancy, fixed-width buckets matching the app's `FootfallBucket`. | Occupancy is floored at zero and the flooring is **counted**. A camera that misses one exit under-counts forever, and a silently clamped figure has been wrong since breakfast. |
| **Queue** (`QueueRule`) | Length in a zone, sustained past a threshold, with hysteresis on the way down. | The wait estimate. Without a `service_s` measured *at this site* it reports the length and leaves `wait_s` as `None`. A screen promising "about 7 minutes" from an invented number is a promise the shop breaks in front of the customer standing in it. |
| **Shelf gaps** (`ShelfGapRule`) | A gap that has persisted, with nobody in front of it. | A shelf it cannot see. A shopper standing at it pauses the persist timer rather than resetting it — see §2.2. Needs a gap classifier that does not exist yet. |
| **PPE** (`PpeRule`) | A person in the zone missing required equipment, past a grace period. | A person the camera cannot see all of. Boxes touching the frame edge are abstained on and counted, because otherwise every supervisor walking past the edge of frame gets a violation notice and after the third one nobody reads any of them. |
| **After hours** (`AfterHoursRule`) | Movement inside the premises outside declared opening hours. | The grace windows around opening and closing — staff cash up after the shutters come down. Reads a fixed UTC offset rather than the host timezone, because a freshly imaged RK3588 is UTC whatever the shop's address says, and `docs/architecture.md` Rule 1 bans ambient-clock reads from testable code. Severity is the hub's (Rule 2); this box does not know whether the premises are armed. |
| **Attendance** (`AttendanceRule`) | Timed in/out punches at the staff door, named only when the match is close **and** unambiguous. | A name. Three separate conditions must hold — a matcher exists, the distance is inside `max_distance`, and the runner-up is `min_margin` further away — or the punch is recorded *unidentified* with the reason, for a human to resolve. Attendance drives pay: a punch on the wrong person docks one person's wages and credits another's, and it surfaces at month end because the underpaid person noticed. |

`NullIdentityMatcher` is what a box with no face model actually gets, and it is not a
placeholder to be replaced before shipping: for every site that has not enrolled a
consenting gallery it is the correct behaviour, and the rule is still useful — timed
punches for a human to name are strictly better than the paper register they replace and
involve no biometric data at all.

---

## 5. What is deliberately not built, and what is owed

**Not built, on purpose:**

- No hub-side severity, no notification policy, no arming state. `docs/architecture.md`
  Rule 2 puts all of that one layer up.
- No shelf-gap classifier, no face model, no PPE model. Stated as plugs, not implied to
  work. See §0 item 9.
- No multi-lane camera. One `NonScanCorrelator` per till, and handing it another till's
  passes raises rather than guesses.
- No real video and no real weights anywhere in the test suite. See §0.

**Owed, and blocking:**

1. **Fold the shim away.** Move `pipeline/rules.py` to `pipeline/rules/zones.py` and
   delete the path-loading in `pipeline/rules/__init__.py`. Owner of `rules.py` to do it.
2. **Fold `RetailEventKind` into `EventKind`.** `pipeline/events.py` owns the vocabulary;
   the retail kinds are currently a parallel `str`-valued enum that serialises
   identically. That works and is tested, but two enums for one concept is a seam that
   will rot.
3. **Wire gap notification into `CameraPipeline`.** The pipeline resets the tracker on
   `frame.gap_before` but does not tell the retail rules; `tests/fixtures/scenes.py`
   calls `ScanLineRule.note_gap()` and `NonScanCorrelator.note_stream_gap()` from the
   driving loop. That belongs in `CameraPipeline.process()`.
4. **Build the retail rules from config.** `pipeline/build.py` builds `ZoneRule` and
   `LineRule` from YAML; the retail rules are constructed in code. `CameraConfig` needs a
   `till:` / `retail:` section and `build_rules()` needs to read it. Until then a site is
   commissioned by editing Python.
5. **Wire the tests into `make` and CI.** `edge-vision/tests` is not in any Makefile
   target or CI job today — see the wiring notes handed to the owner of those files.
6. **Extend `tools/check_no_wallclock.py` to `edge-vision/`.** It currently skips the
   directory. When it is extended, `pipeline/clock.py` needs the same `# noqa: wallclock`
   allowance `sim/` gets, or the adapter itself fails the lint.

---

## 6. How to verify these claims yourself

```bash
cd edge-vision
PYTHONPATH=.:tests python -m pytest tests -q                       # all 227
PYTHONPATH=.:tests python -m pytest tests/test_nonscan.py -q       # the mechanism
PYTHONPATH=.:tests python -m pytest tests/test_accuracy.py -q -s   # prints the table
PYTHONPATH=. python -c "from pipeline.rules import TuningStore; \
  s = TuningStore.load('pipeline/rules/tuning.example.yaml'); \
  print(s.site_ids, 'advisory:', s.advisory_sites())"
```

The fixture scenes are `edge-vision/tests/fixtures/data/*.json`, regenerated with
`PYTHONPATH=edge-vision python edge-vision/tests/fixtures/generate.py` — which is where
the hand-chosen labels are written down. Each one carries a `doc`
field saying what it depicts and a `ground_truth` block with a `note` saying who wrote the
labels and how. `till_lane_nonscan.json` also carries `known_limitations`, which names the
one basket the system is expected to miss and why — that is the reason the recall figure
in §0 is 0.75 and not 1.0, and a suite that reported 1.0 by leaving the case out would be
describing a system that does not exist.
