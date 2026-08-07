# Phase 5 — The App: Review

**What this document is.** An honest accounting of the phone client: what it delivers, how it
decides which wire a tap goes down, what was deliberately left out, and the list of things that
cannot be finished without hardware in a hand. It also records the integration pass over
`app/` and `edge-vision/` — what was found joined only by a test harness, and what is joined
now.

It is the document to read before deciding Phase 5 is done, and before quoting a delivery date
for anything that depends on it.

**Status at the time of writing:**

```
app/          335 tests passing, 6 suites, 5.7 s          (npx jest)
              tsc --noEmit clean                          (npm run typecheck)
              81.5 % statements / 71.0 % branches of src/**/*.ts
edge-vision/  259 tests passing, 5 files, 9.5 s           (python3 -m pytest edge-vision/tests -q)
```

Neither suite needs an emulator, a device, a camera, a GPU, model weights or a network.

---

## 0. THREE THINGS THAT WERE NOT RUNNING AT ALL

Read this section first. Each of these passed every check anyone was running, and each was
inert.

### 0.1 Three of the app's six test suites had never executed

`app/jest.config.js` matched `**/__tests__/**/*.test.ts`. The three largest suites in the
repository — the consumer shell (1,561 lines), installer mode (1,252) and the Business shell
(993) — are `.test.tsx`, because they import types out of `.tsx` screens. The pattern matched
none of them.

`npx jest` reported **98 passing tests in 3 suites** and was green. The true figure was 324 in
6. Roughly 3,800 lines of tests, covering the correlator, the review workflow, the PDF writer,
the QR parser, the signal survey, the sign-off gate and all five consumer screen models, had
never once run. They all passed when the pattern was widened to `*.test.ts?(x)` — which is the
worst version of this bug, because nothing was broken and so nothing would ever have drawn
attention to it.

`collectCoverageFrom` had the matching hole: it listed three folders, so most of `src/` — both
of the other shells in their entirety — reported no coverage number at all, which reads as "not
measured" and was in fact "not looked at". It now covers every `.ts` under `src/`.

### 0.2 The edge-vision till was joined only inside a test fixture

`ScanLineRule` produces `ItemPass` records; `NonScanCorrelator` consumes them. Nothing in the
shipped package connected the two. The only code that did was the driving loop inside
`edge-vision/tests/fixtures/scenes.py`.

A real box running `python -m pipeline run` would have counted every item across the belt and
thrown all of them away. Every basket would have been reported clean — which is byte-for-byte
what a working till in an honest shop looks like, so the feature would have been *silently*
absent rather than visibly broken.

Two related gaps travelled with it:

- **Stream gaps reached nothing but the tracker.** `CameraPipeline.process()` reset the tracker
  on `frame.gap_before` and told no rule and nothing downstream. `ScanLineRule.note_gap()` and
  `NonScanCorrelator.note_stream_gap()` existed, were tested, and were called only by the
  fixture. After a gap a re-acquired subject gets a new track id, so one item can cross the scan
  line twice; the taint and the refusal that exist to stop that turning into an accusation were
  both dead in production.
- **The retail rules could not be built from a config file.** `build_rules()` built `ZoneRule`
  and `LineRule` only. Footfall, queue, shelf gap, PPE, after-hours, attendance and the scan
  line were all constructed in Python, so commissioning a shop meant editing source on the box.

`docs/phase-6-review.md` §5 named all three as owed work. They are done; see §5 below.

### 0.3 The Business store advertised a retry it never performed

`BusinessStore`'s class docstring says a review is "retried until it lands".
`BusinessStoreOptions.retryDelaysMs` and `DEFAULT_RETRY_DELAYS_MS = [1000, 4000, 15000, 60000]`
were declared, exported from `src/business/index.ts`, and read by nothing. A failed post sat in
the outbox until the manager happened to pull to refresh.

The case that matters is the manager who confirms a loss, sees the row change, and puts the
phone back in their pocket. Implemented, on the connection layer's injected `Clock` so the
sixty-second backoff is testable in microseconds, with the last delay repeating rather than
giving up.

---

## 1. What the app delivers

`app/` is one React Native codebase — 94 files under `src/`, ~22,000 lines, plus ~6,300 lines of
tests — holding **three shells over one connection layer**. They are shells, not applications:
they share the socket, the REST client, the command gate, the clock, the error vocabulary and
the wire coercions.

### 1.1 The connection layer (`src/connection/`, `src/api/`)

Plain TypeScript with no `react-native` import anywhere in it. Time is injected (`Clock`),
sockets are injected (`WebSocketFactory`), HTTP is injected (`FetchLike`). That is why the
entire question of *whether a light switches* can be exercised on a CI box with no emulator, no
Metro bundler, no device and no network — and it is the single most valuable property the app
has.

- `discovery.ts` — an ordered probe of hub candidates over plain HTTP `/health`, and a written
  explanation of why it is not mDNS.
- `socket.ts` — the WebSocket to the hub, with connect timeout, heartbeat and reconnect backoff.
- `commandGate.ts` — the one door every control command goes through, and the one place that
  decides a command cannot be delivered and **discards** it.
- `manager.ts` — LAN-versus-tunnel path selection and promotion.
- `stateStore.ts` — live entity state, pushed, never polled.
- `rest.ts` — reads, and a hard refusal to carry a control command.
- `coerce.ts` — the wire coercions, in one place (new; see §3.1).

### 1.2 The consumer shell (`src/screens/`, `src/navigation/`, `src/components/`)

Five tabs — Home, Energy, Rooms, Health, Guardian — built as **models plus rendering**. Each
screen is a pure `.ts` model that turns the hub's snapshot into text and controls, plus a thin
`.tsx` file that draws it. The models are fully tested; the `.tsx` files are checked two ways,
by `tsc` against the model types and by a source scan that fails the build if any of them
contains a user-visible string that did not come out of a catalogue.

Bilingual, English and Malayalam, 254 keys across two catalogues, both locales complete. The
language switch is in the header rather than in settings, because the person who most needs
Malayalam is frequently not the person who set the phone up.

### 1.3 The Business shell (`src/business/`)

Six screens over one store: incident feed, incident detail, attendance, footfall, camera health
and export. Underneath them, all plain TypeScript: the non-scan correlator, the review state
machine, the feed and its rankings, attendance from punches and shifts, footfall bucketing, a
camera-health judgement, a CSV writer and a **PDF writer** — a real one, structurally valid
files with an xref table, Helvetica metrics and honest reporting of characters the core fonts
cannot draw.

`src/business/correlate.ts` is deliberately identical to
`edge-vision/pipeline/rules/nonscan.py`, down to using FNV-1a 64 rather than SHA-256 for the
incident id, so that the same basket judged on the box and in the app de-duplicates instead of
appearing as two accusations against one person.

### 1.4 Installer mode (`src/installer/`)

Eight screens. The brief is one sentence: **it has to work in a house with no internet**, because
provisioning happens before the site has working WiFi. So the QR parser (with CRC), the signal
survey and its thresholds, the survey validation, the durable ordered outbox, the photo record
and the sign-off gate are all headless and all tested against the case where nothing is
reachable.

A light palette rather than the Business shell's dark one, and that is not taste: an installer
works in daylight on a terrace, holding a phone at arm's length above a distribution board.

---

## 2. The connection model, in plain terms

**On the house WiFi, the app talks to the hub directly. Nothing about a light switch touches the
internet.** That is the architectural promise in `docs/architecture.md`, and this is how the app
keeps it.

1. **Find the hub first, always.** Before the cloud is considered at all, the app probes a short
   ordered list of addresses — the one that worked last time, the hostname the router serves,
   anything the installer pinned — with a single HTTP `/health` request each and a 600 ms cap.
   On a LAN that answers in single-digit milliseconds. It also checks the hub's *site name*,
   because DHCP will hand your old IP to a television, and a phone at a friend's house who also
   has Veyviz would otherwise switch their lights.

2. **Control goes down a socket that is already open.** One WebSocket, held. No handshake in
   front of the light coming on. Away from the house the same socket runs over the cloud tunnel
   (`wss://`), and the *only* difference the screens see is a status pill that says "remote".

3. **Reads go over REST.** The entity list, diagnostics, alerts, provisioning, and everything the
   Business shell fetches. These are page loads; keeping them off the control socket means a slow
   diagnostics fetch cannot sit in front of a tap. The REST client **refuses** to send a control
   command — `POST /api/v1/command` exists on the hub and is genuinely useful with curl, and the
   app raising `ControlPathViolationError` rather than merely documenting the rule is what keeps
   there being one door.

4. **Live state is pushed.** Entity states arrive on the socket and land in a store the screens
   read. Nothing polls a house for a light's state; that is how a phone's battery goes.

5. **A command that cannot be delivered is discarded, and said so.** There is no command queue.
   If the link is down when you tap, the tap fails, visibly, in words — "nothing was sent". This
   is the rule people find surprising and it is the right one: a light that comes on ten minutes
   later, when the link happened to come back, is a light nobody asked for, in a room somebody
   has left. The gate is the single place that decision is made.

6. **A review is not a command.** The Business shell's outbox deliberately *does* retry — a
   manager confirming a loss is writing a durable record, not actuating anything, and losing it
   because a shutter was down is the wrong failure. The two are kept apart on purpose and the
   distinction is written into both files.

7. **The installer's outbox is durable and ordered.** Provisioning is ordered, the phone will be
   killed by a battery saver, and the network will lie about whether something arrived. So every
   mutation is written to a key/value store immediately, the queue is idempotent, and it drains
   to the hub and the cloud separately as each becomes reachable.

---

## 3. What the integration pass changed

### 3.1 One coercion layer, not three

`src/api/client.ts`, `src/screens/shell/parse.ts` and `src/business/api.ts` each carried a
private copy of the same eight total functions — `asRecord`, `asString`, `asNullableString`,
`asNumber`, `asNullableNumber`, `asArray`, `asBoolean`, `asTriState`.

Three copies of a total function look harmless. This set was not: `asNullableString` returned
`null` for an empty string in two of them and `''` in the third. So `room: ""` from the hub
rendered as "Unknown" on the Rooms screen and as a blank label on the diagnostics screen, from
the same byte on the wire. **A duplicated coercion layer does not break, it disagrees**, and
nothing fails until a customer reads it.

They now live in `src/api/coerce.ts`, exported from `src/api`, with the two rules they encode
written down: a missing number is `null` and never `0`; an empty string is absence and not a
value. `__tests__/api.test.ts` holds a source scan that fails the build if any file outside
`coerce.ts` declares one of them again, plus an identity check that the three readers hold the
same function objects rather than equivalent ones.

The `asEpochMs` reader moved with them, and it matters more than it looks: the hub sends ISO
8601 and the vision box sends unix seconds, both arrive in this app, and a seconds value read as
milliseconds puts an incident in January 1970.

### 3.2 The Business store runs on the app's clock

`BusinessStoreOptions.now: () => number` became `clock?: Clock` — the same injected clock the
socket, the command gate and discovery use. One clock rather than two is what makes the review
backoff testable, and it removes the last place in the app that was going to reach for
`Date.now()` on its own.

---

## 4. What the integration pass changed in `edge-vision/`

### 4.1 The `rules.py` shim is gone

`pipeline/rules.py` held `ZoneRule`, `LineRule` and `RuleEngine`; the retail rule set needed a
package, and a package named `rules` shadows a module named `rules.py` in the same directory.
For one week `pipeline/rules/__init__.py` loaded the old module **by path** and republished it as
`pipeline.rules._legacy`, because the two files belonged to two workflows running at once.

The module is now `pipeline/rules/zones.py`, the path loading is deleted, and
`pipeline/rules.py` no longer exists. Every `from pipeline.rules import ZoneRule` is unchanged.
The guard test additionally asserts that the retail rules subclass the *same* `Rule` — two
`Rule` classes would have meant `RuleEngine` silently skipping half the rule set — and that the
old file is gone rather than shadowed and left behind.

### 4.2 A stream gap now reaches every rule and everything downstream

`Rule.note_gap(ts)` is a hook on the base class, so a rule added later inherits the notification
instead of quietly never receiving one. `CameraPipeline.process()` calls it on every rule when
`frame.gap_before`, alongside the existing tracker reset.

For everything that is *not* a rule there is `PipelineObserver`, with `on_frame` and
`on_stream_gap`. The correlator is not a rule — it joins one till's passes to that till's POS
export, which is a different clock, a different source and a different lifetime — and this is
how it is told.

### 4.3 `TillLane`: the join, in the shipped package

`pipeline/till.py` is a `PipelineObserver` that does the three things the fixture's loop was
doing: feeds the retrospective buffer, drains the scan line into the correlator in order, and
reports stream gaps. `build_camera()` attaches it and exposes it as `pipeline.till`.

It refuses at construction to pair a scan line with a correlator for a different till, and
`SiteConfig` refuses a `till_id` that appears on two cameras — two correlators for one till each
see half the items and both report the other half as unscanned.

It does **not** fetch baskets. See §6.

### 4.4 Retail rules from configuration

`CameraConfig` gained `till:` and `retail:` sections. Geometry lives there; every *threshold*
still lives in the site's versioned, fingerprinted tuning file, and `SiteConfig` gained
`site_id` and `tuning_path`. The split is deliberate: geometry is an install-time fact about
where a camera points, and a threshold is an operational decision somebody signs for.

A site with no tuning file runs on the shipped defaults, which are `advisory_only=True` and
`attribute_to_cashier=False` — the correct state for a site whose feed nobody has reviewed.
`python -m pipeline check` now echoes the till, every retail shape, and which of the two tuning
sources is in force with the words `advisory` or `LIVE, names cashiers`.

`pipeline/config.example.yaml` gained a worked till camera and is validated by a test, because a
worked example nobody validates is a worked example that drifts — and it is the only
documentation of these sections an installer will actually read.

### 4.5 Two build-time defects found on the way

- **`backend: scripted` could not be built from a config file at all.** `NullDetector` and
  `WalkerDetector` accept the uniform keyword set `DetectorConfig.build_kwargs()` passes;
  `ScriptedDetector` was missing `max_detections`, so naming it in a config raised a `TypeError`
  from three modules deep. Fixed, with a test that builds every weightless backend through a real
  config stanza.
- **The fakes could not emit a retail label.** `FAKE_LABELS` was RF-DETR's COCO subset, so a till
  camera could not be commissioned on `backend: null` — which is exactly how an installer proves
  an RTSP URL and a scan line before anybody argues about a model. The fakes now carry
  `item`, `shelf_gap`, `helmet` and `vest` as a separate, named, documented set.

  **The refusal this could have weakened is deliberately intact.** RF-DETR does not carry those
  labels and must not: it genuinely cannot find an item on a belt. Point a till camera at
  `rfdetr-nano` and `CameraPipeline` still fails at build naming `item`, which is the box telling
  the installer the retail model does not exist yet rather than running all day and reporting an
  honest-looking shop. There is a test for that specific failure.

### 4.6 The licence gate

Green, and it was green before this pass. `edge-vision/tests/test_licence.py` — 34 tests —
reads licence metadata rather than blacklisting names, checks the installed environment, every
`requirements*.txt` in the repository including commented-out optional lines, the import graph
for a vendored tree that never passed through pip, and the runtime `DetectorSpec` of every
shipped detector. Its own tripwire (`test_the_audit_actually_saw_the_environment`) fails if the
audit scanned nothing, so it cannot pass vacuously.

Nothing in this pass added a dependency to `edge-vision/requirements.txt` or to `app/`, and the
gate was re-run after every change.

---

## 5. What is deliberately deferred

Each of these is a decision. None of them is waiting on someone remembering.

**In the app:**

- **No React Native project scaffold.** There is no `App.tsx`, no `index.js`, no `app.json`, no
  `metro.config.js`, no `babel.config.js`, and no `android/` or `ios/`. `app/` is the *logic and
  the screens*; the native project that hosts them is a separate, mostly generated artefact, and
  generating it now would freeze a React Native version months before anyone builds an APK.
  Everything in `src/` is written to be mounted by such a project and nothing in it assumes one.
- **No shell router.** The three shells have no common root that picks between them, because the
  thing that would decide — which product line an account holds — does not exist on the hub or
  the cloud yet. Inventing an entitlement model in the phone client would put policy in the
  window, which is the one thing `docs/architecture.md` says the App layer must not hold. Each
  shell is a component with an explicit props contract, and the root that mounts one is a
  twenty-line file once that field exists.
- **No navigation library.** Five tabs with no stack, no deep links and no modal routes is a
  `useState` and a switch. A dependency that brings a native module, a linking config and a
  version matrix to do that is a dependency that will one day break an app release for a house
  that needed a leak alert.
- **No mDNS.** Reasoned at length in `src/connection/discovery.ts`: it needs a native module (so
  the one piece of code deciding whether the app takes the fast path would be the one piece with
  no test), and Indian consumer routers are the worst case for multicast — client isolation, IGMP
  snooping and band steering each break it on a meaningful slice of the installed base. When it
  is added it becomes a fourth source of candidates feeding the same probe.
- **No push notifications, no background sync, no secure-element storage.** All three need a
  native module and a real device. The seams are cut: `KeyValueStore`, `SyncTarget`,
  `NotificationListener`.
- **No rendering tests.** The `.tsx` files are not executed by the suite. They are covered by
  `tsc` against the model types and by the hardcoded-string scan; running them needs a renderer,
  and a renderer needs an emulator. The trade is explicit in `jest.config.js`: 81.5 % of the
  `.ts` is measured, and the uncovered remainder is concentrated in the two React hooks
  (`useCommand.ts`, `useShellData.ts`) and the theme constants, which are exactly the files a
  renderer would be needed for.

**In edge-vision:**

- **No POS feed.** `TillLane.ingest_basket()` is the door and nothing knocks on it. A till's
  export arrives over a network share, an FTP drop or a vendor API, differently at every till in
  the country. Writing one here would be writing a shop.
- **`RetailEventKind` is still a parallel enum to `EventKind`.** It serialises identically and is
  tested, but two enums for one concept is a seam that will rot. It was left because folding it
  touches `pipeline/events.py`'s vocabulary, which is a bigger blast radius than this pass
  wanted; it is the top of the next list.
- **No shelf-gap classifier, no face model, no PPE model.** Stated as plugs in the code, not
  implied to work. `NullIdentityMatcher` is what a box with no face model actually gets, and for
  a site with no consenting enrolled gallery it is the *correct* behaviour, not a placeholder.

---

## 6. What needs a real device, not more code

This is the list that cannot be closed from a keyboard. Nothing below is blocked on design.

**Needs a phone in a hand:**

1. **The camera.** `onScanRequest` returns a QR payload string. The parser, the CRC, the
   normalisation and every rejection case are tested; whether a phone can read a printed code on
   a device already screwed into a wall box, in a hallway, is not.
2. **RSSI sampling.** `onSampleRssi` returns dBm. The survey maths, the thresholds from
   `docs/install-survey.md`, the verdicts and the marginal band are tested against numbers. What
   a real handset reports, how often, and how much it varies between Android vendors decides
   whether `MARGINAL_FLOOR_DBM` is right.
3. **Signature capture.** `onCaptureSignature` returns a `Signature`. The sign-off gate that
   refuses a handover without one is tested; a finger on glass is not.
4. **The motion sensor.** `settleSeconds` feeds the signal test's "hold still" requirement.
5. **The share sheet.** `onShare` receives generated PDF and CSV bytes. The PDF is structurally
   valid and the bytes are correct; whether Android's share target opens it is a device question.
6. **Clip playback.** `onPlayClip` on the incident detail screen, and `onBranchLan` deciding
   whether it is even offered.
7. **Real latency on the two paths.** `LOCAL_LATENCY_BUDGET_MS` is a design value. The number
   that matters is the one measured from a phone, on a customer's router, to a hub on an SD card,
   and then the same tap over the tunnel — because the whole LAN-first architecture is justified
   by the gap between them, and that gap has never been measured.
8. **Reconnect behaviour on a real handset.** Android and iOS both suspend sockets aggressively.
   The backoff is tested against a virtual clock; what a phone does on screen-off, on a WiFi-to-
   mobile-data handover, and on returning to the house after four hours away, is not.
9. **Malayalam rendering.** The catalogue is complete and every string is measured by the
   hardcoded-string scan. Whether the Malayalam strings *fit* — on a 5-inch screen, at the system
   font scale a person who needs Malayalam is likely to have set — needs a device and a person.

**Needs a shop:**

10. **A POS integration, from one real till.** See §5. Until one exists the non-scan feature has
    a camera half and no till half in production.
11. **The 500-basket labelled corpus**, and everything in `docs/phase-6-review.md` §0 that
    depends on it. Nothing in this pass changed that: the accuracy figures in this repository are
    from coloured rectangles on a grey background and must not appear on a slide.

**Needs a house:**

12. **A hub to talk to.** Every one of the app's 335 tests runs against a `FakeHub`. The hub's
    real `/health`, `/entities`, `/diagnostics` and WebSocket protocol exist in `hub/`, and the
    two have never been pointed at each other. That is the first integration to do and it needs
    nothing but an afternoon and a Raspberry Pi.

---

## 7. How to verify these claims yourself

```bash
cd app && npx jest                 # 335 tests, 6 suites
cd app && npx jest --coverage      # 81.5 % statements of src/**/*.ts
cd app && npx tsc --noEmit         # every screen prop against every model type

python3 -m pytest edge-vision/tests -q                    # 259 tests
python3 -m pytest edge-vision/tests/test_wiring.py -q      # the joins in §4
python3 -m pytest edge-vision/tests/test_licence.py -q     # the AGPL gate

PYTHONPATH=edge-vision python3 -m pipeline check \
  --config edge-vision/pipeline/config.example.yaml        # echoes the till and the tuning
PYTHONPATH=edge-vision python3 -m pipeline licences        # the audit, as a customer's lawyer asks
```

Neither `app/` nor `edge-vision/` is wired into `make` or CI yet. Both are owned by another
workflow; the exact targets and jobs they need were handed over rather than applied, and until
they land the commands above are the only thing running these 594 tests.
