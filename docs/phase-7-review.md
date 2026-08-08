# Veyviz — Phase 7 review, and the project handover

**What this document is.** The account of the whole repository, written for one reader:
the person deciding whether to spend money building hardware against it. It says what
exists, what the gates actually prove, and — at greater length, because it is the part
worth paying for — **what is not proven**. The numbers below were produced by running the
suites on the date of record, not copied from the earlier phase reviews. Where a phase
review's figure and the measured figure disagree, the measured figure is here and the
difference is named.

**Date of record:** 2026-08-07. Commit `09dd08e`, working tree dirty with the Phase 7
tooling changes. Python 3.11.15, PostgreSQL 16.13, Node v22.22.2, ESPHome 2026.6.5.

**One thing moved while this was being written**, and it is left visible rather than tidied
away: the `db.hold1` entity warning described in `hardware-switch.md` §3.1 and §7 was closed
in `hub/veyviz_agent/site.py` between the first and second runs of the hardware preflight.
§3.3 records both readings and why the change matters more than the fix.

**The one-sentence version.** Seven phases of software exist and are gated by 2,121
passing tests, 20 scenarios and a mutation check that proves the safety scenarios can
fail — and **not one line of it has ever run on a physical board, the firmware has never
been compiled to a binary, and the two headline numbers a customer would be shown (vision
accuracy, rupees) rest on synthetic fixtures and secondary sources respectively.**

---

## 1. The verification run of record

Every line below is real output from this checkout on the date of record. Reproduce any of
it with the command in the left column.

| Command | Result |
|---|---|
| `make lint` | `check_no_wallclock: 124 file(s) clean.` (after `compileall` over `sim hub cloud tools edge-vision`) |
| `make test-sim` | **411 passed** in 39.70 s |
| `make test-tools` | **124 passed, 1 skipped** in 4.64 s — the skip is `test_hardware_mode.py:699`, `could not import 'aioesphomeapi'` |
| `make test-hub` | **757 passed** in 166.77 s (756 before the `site.py` change noted above, which adds `test_the_hub_names_no_hold_channel_the_node_does_not_publish`) |
| `make test-cloud` | **238 passed**, 1 warning, in 55.82 s, against a real PostgreSQL 16.13 |
| `make test-vision` | **259 passed** in 9.38 s |
| `make test-app` | **335 passed**, 6 suites, in 9.20 s |
| `make sim` | **20 scenario(s): 20 PASS, 0 FAIL, 0 ERROR, 0 PENDING**, 314 assertions |
| `make mutation` | 7 safety rules, **all 7 CAUGHT** |
| `make lint-firmware` | `lint-firmware: 7 device config(s) valid` |
| `make entity-diff` | `All 7 device type(s) expose an identical entity set.` |
| `make licence` | 34 tests; `no AGPL package declared in the tree or installed in this environment` |
| `make check-vision-config` | `2 camera(s) OK`; tuning `advisory` |
| `make typecheck-app` | `tsc --noEmit` clean on Node v22.22.2 |
| `make dev-stack-smoke` | both compose entrypoints started and stepped a virtual house |
| `make compose-check` | `compose: 'up' starts sim hub cloud` |
| `make coverage` | green — every floor met; figures in §1.2 |

**Total: 2,121 tests passing, 1 skipped, across six suites and two languages.**

Two figures moved since the phase reviews were written, and both moved up:

- The cloud suite is **238**, not the 237 in `phase-4-review.md` §1.
- `make sim` reports **20 scenarios with 0 PENDING**. `phase-1-review.md` §2 records
  19 scenarios with 4 PENDING; the hub arrived, the four hub-dependent scenarios turned
  green, and `gate_photocell_reopens_barrier` was added — which closes the gap
  `phase-1-review.md` §3 called "the largest gap in Phase 1's coverage".

### 1.1 What the mutation check caught

Passing scenarios are worth nothing unless they can fail. `make mutation` breaks each
safety rule on a throwaway copy of the tree and fails if the guarding scenario stays
green:

```
  CAUGHT   geyser_self_starts_after_outage        -> power_outage_and_restore
  CAUGHT   wall_switch_needs_the_hub              -> hub_offline_wall_switch_still_works
  CAUGHT   pump_runs_dry                          -> geyser_dry_run_attempt
  CAUGHT   pump_overflows_the_tank                -> tank_overflow_prevention
  CAUGHT   meter_trusts_a_modified_sine_wave      -> inverter_modified_sine
  CAUGHT   barrier_stops_but_does_not_reverse     -> gate_photocell_reopens_barrier
  CAUGHT   radar_never_bleeds_through_a_partition -> mmwave_neighbour_bleed_through
```

### 1.2 Coverage, measured

`make coverage` completed green on this run. Every tree carries a package floor **and** a
per-module floor on the modules its phase contract turns on, because a package average
lets one thin module hide behind twenty healthy ones:

| Tree | Measured | Package floor | Contract modules, gated individually |
|---|---|---|---|
| `sim/` | **89.69 %** | 80 % | — |
| `hub/veyviz_agent` | **91.54 %** | 80 % | `rules`, `presence`, `house_state`, `tariff` — all ≥ 80 % |
| `cloud/` | **92.41 %** | 85 % | `db.py`, `app.py` — both ≥ 85 % |
| `edge-vision` | **91.01 %** | 85 % | `rules/nonscan`, `rules/retail`, `rules/tuning` — all ≥ 80 % |
| `app/src` | **81.59 %** stmts, 82.05 % lines, 70.93 % branch, 68.56 % funcs | 80 / 65 | — |

The app's figure is the one to read carefully. It measures `.ts` only; the `.tsx` screens
are not executed by any test, and the uncovered remainder is concentrated in the two React
hooks and the theme constants — exactly the files a renderer would be needed for. See §4.5.

### 1.3 What the mutation check actually protects

This is the single most load-bearing check in the repository, because it is the only one
that tests the tests. It is also the check that found a real defect on its first run
(`phase-1-review.md` §2.1): `power_outage_and_restore` passed with the restore policy
deleted, because the physics of a fail-open contactor produced the asserted outcome on its
own. Seven rules is not many. It covers the relay, pump, meter, gate and radar rules; it
does **not** cover anything in the hub's rule engine, the cloud's isolation model, the
app's command gate or the vision correlator.

---

## 2. What exists, phase by phase

| Phase | Tree | Lines (source + its own tests) | Gated by |
|---|---|---|---|
| 1 — Simulator | `sim/` | 17,058 lines Python | 411 tests, 20 scenarios, 7 mutations |
| 2 — Firmware | `firmware/` | 1,774 lines YAML, 7 devices | `esphome config` ×7, entity diff ×7 |
| 3 — Hub | `hub/` | 42,475 lines Python | 757 tests + the 4 hub scenarios |
| 4 — Cloud | `cloud/` | 21,790 lines Python | 238 tests on real PostgreSQL RLS |
| 5 — App | `app/` | 28,210 lines TS/TSX | 335 tests, `tsc` clean |
| 6 — Edge vision | `edge-vision/` | 13,883 lines Python | 259 tests, AGPL licence gate |
| 7 — Tooling | `tools/`, `Makefile`, CI, compose | 8,966 lines Python under `tools/`, plus `flash.sh`, a 427-line Makefile and 6 CI jobs | 121 tests, `make check` |

### Phase 1 — the simulator

A deterministic physical model of a Kerala house: solar position, first-order room thermal
integrated analytically (so a 300 s step is as accurate as a 1 s step), grid with sag,
inverter with a `MODIFIED_SINE` waveform, tank and sump hydraulics, occupancy with typed
partitions, and virtual ESP32-C3 nodes exposing the ESPHome native API. All time is
virtual and all randomness is seeded, enforced by an AST pass (`tools/check_no_wallclock.py`)
that reported **124 files clean** on this run.

The value of this layer is that the fifty-six-day fridge-seal scenario runs in seconds and
`daylight_no_lights` does not depend on what time it is where the developer sits.

### Phase 2 — the firmware

Seven device configs over five types, all validating on ESPHome 2026.6.5. `make entity-diff`
proves the entity set each config registers is identical to the simulator's manifest:

```
  MATCH   db-main             21 entities == sim/db_module
  MATCH   gate-main           14 entities == sim/gate
  MATCH   presence-bed1       20 entities == sim/presence
  MATCH   presence-living     20 entities == sim/presence
  MATCH   sw-bed1             23 entities == sim/switch4
  MATCH   sw-living           23 entities == sim/switch4
  MATCH   utility-pump        16 entities == sim/utility
```

That diff is the seam between Phase 1 and Phase 2 and it is clean. **It is also the entire
extent of what has been verified about the firmware** — see §4.1.

### Phase 3 — the hub

The largest tree in the repository (42,475 lines) and the only phase with no review
document of its own. Its account of itself is 757 tests and the four scenarios it turns
green: `slab_crossing_warning`, `guest_arrival_no_alert`, `night_wander_no_alert` and
`window_entry_while_armed_alerts`. Those four were written during Phase 1 as PENDING, with
`VEYVIZ_REQUIRE_ALL=1` available to promote PENDING to a hard failure — the mechanism that
stopped "we will do it in Phase 3" from becoming permanent. It worked: they are green and
nothing is PENDING today.

Coverage is gated twice — a package floor of 80 % plus individual floors on `rules`,
`presence`, `house_state` and `tariff`, so one thin contract module cannot hide behind
twenty healthy ones.

### Phase 4 — the cloud

Multi-tenant, and the isolation is PostgreSQL's rather than the application's: 27 tenant
tables with `ENABLE` **and** `FORCE ROW LEVEL SECURITY`, policies reading a
transaction-local `veyviz.tenant_id`, `WITH CHECK` on writes as well as `USING` on reads,
and guest-pass expiry enforced inside the read policy itself so a closed window stops
returning rows at that instant with no job to run. The isolation tests use raw `psycopg`
with no ORM in the path, so they would still pass with every `.filter()` in the service
deleted. There is no SQLite fallback, deliberately: an engine without RLS would run the
suite green while proving nothing.

The cloud is not on the control path, and that is proven structurally as well as by test:
there is no `commands` table, no `desired_state` column and no queue pointed at a house.

### Phase 5 — the app

One React Native codebase holding three shells (consumer, Business, installer) over one
connection layer. The connection layer has no `react-native` import in it at all — time,
sockets and HTTP are injected — which is why the question *does a tap switch a light* can
be exercised on a CI box with no emulator. Bilingual English/Malayalam, 254 keys, both
locales complete.

The rule that will surprise people: **a command that cannot be delivered is discarded**,
visibly, with no queue. A light that comes on ten minutes later in a room somebody has
left is a light nobody asked for.

### Phase 6 — edge vision

Non-scan detection (till camera correlated one-to-one against the POS export), footfall,
queue, shelf gaps, PPE, after-hours and attendance. Every rule states the case it refuses
to judge, and the refusals are the reviewable part: a new site is `advisory_only=True` and
`attribute_to_cashier=False` by default, and setting both live at once is a load error.
The AGPL licence gate (`make licence`) is a commercial constraint enforced as a build
failure, and it checks both what is declared in the tree — including commented-out
optional dependencies — and what is actually installed.

### Phase 7 — the tooling

One `make` surface (`make check` = lint, test, sim, mutation, lint-firmware, entity-diff,
licence, check-vision-config, typecheck-app, dev-stack-smoke, compose-check), six CI jobs,
a compose stack, and the four field tools: `flash.sh`, `provision.py`, `calibrate.py`,
`hardware_mode.py`. The CI self-tests five of its own gates against a deliberately-bad
input — the wall-clock linter, the hub's narrower allowance, the cloud's profile, the
firmware linter and the licence gate — and the cloud profile and the licence gate are
additionally self-tested against a deliberately-*good* one, because a check that only ever
rejects would pass just as happily if it rejected everything, and a validator nobody has
watched fail is a validator that passes forever.

---

## 3. The deliverable check

Three claims were made about this repository. Each is tested here rather than restated.

### 3.1 Does `docker-compose up` work?

**Validated, not run — and it has never been run anywhere.**

`make compose-check` passes:

```
docker compose config --quiet
compose: 'up' starts sim hub cloud
```

A bare `up` starts five services — `postgres`, `cloud-migrate`, `cloud`, `hub`, `sim` —
with `checks` behind a `checks` profile so `up` does not block on a test run.
`make dev-stack-smoke` executes the actual entrypoint both containers run
(`tools/dev_stack.py house` and `tools/dev_stack.py hub`), without Docker, and both
started and stepped a virtual house on this run. So the command lines in the compose file
are ones that have been executed rather than ones that look plausible.

**But there is no Docker daemon in this environment** — `docker version` reports client
29.3.1 and then `failed to connect to the docker API at unix:///var/run/docker.sock`. So
`docker compose up` itself has not been executed here, and `phase-4-review.md` §8 item 12
records the same for the environment Phase 4 was built in. CI builds the cloud image and
runs `compose-check` on every push; **nobody has watched the five containers come up
together and talk to each other.** Budget an afternoon for the first `up` to fail on
something ordinary — an image pull, a volume permission, a health-check timing.

One consequence worth knowing before the first `up`: the stack runs **two separate virtual
houses**, not one shared one. `sim/esphome_api.py` is an in-process model with no socket
in it, so a hub in one container cannot dial a simulator in another. The two services
demonstrate two different claims (a house with nothing in charge; the same house with a
real agent) rather than one topology.

### 3.2 Does `make sim` prove behaviour without hardware?

**Yes, and this is the strongest thing in the repository.**

Twenty scenarios, 314 assertions, spanning fifty-six days of virtual time, in tens of
seconds of real time, with no hardware, no network, no emulator and no GPU. The scenarios
are the specification: `sim/scenarios/*.yaml` is where a rule stops being prose and
becomes something that can fail. `make mutation` then proves seven of them can go red.

What "proves behaviour" means here needs stating precisely, because it is narrower than it
sounds. It proves the *modelled* behaviour of the *modelled* devices. Where the model and
a real board disagree, every scenario is confidently green and wrong — and there is no
test in this repository that can tell you that has happened. `docs/esphome-fidelity.md` is
the audit that tried to bound that risk by reading real ESPHome source; it is an argument,
not a measurement.

### 3.3 Does `make hardware` switch without source changes?

**Yes for the mechanism; the site is not ready, and it says so.**

The seam is one line of Phase 1 — `agent.attach(world=None, clients=None)` — and the agent
has no way to ask where its clients came from. There is no `if simulated:` anywhere.
`tools/hardware_mode.py check` fingerprints every `.py`, `.sh` and `.yaml` under `sim/`,
`hub/`, `tools/`, `cloud/` and `firmware/`, plans the device set in both modes, and
fingerprints again;
`tools/tests/test_hardware_mode.py::test_flipping_the_mode_writes_no_source_file` does the
stronger version by actually flipping real → simulated → real, and
`test_the_fingerprint_would_notice` proves the digest can move at all.

The preflight on this checkout, run with `--against firmware` (note that the tool's word
"compiled" here means `esphome config` — the validated configuration, not a binary; see
§4.1):

```
  PASS   mode          real (from --mode)
  PASS   bindings      6 device(s) bound
  PASS   switch        all 6 devices flip sim.esphome_api.APIClient -> tools.hardware_mode.RealDeviceClient
  PASS   entities      all 26 references resolve against compiled firmware
  FAIL   credentials   the key is the template one from secrets.example.yaml
      fingerprint: 905f28def18e
  FAIL   library       aioesphomeapi is not importable by /usr/local/bin/python3
  SKIP   reachability  --offline: no node was dialled, so nothing here is evidence about hardware
```

Three things to read out of that:

1. **The switch itself passes.** The flip is configuration only.
2. **The two FAILs are correct answers, not defects.** The checked-in API key is the
   example one — it is printed in this repository, so every install that kept it would
   share one key with every reader of the git history. And `aioesphomeapi` is not in
   `requirements-dev.txt`, so real mode currently has no transport installed. Both are
   things an installer must do, and both are named rather than assumed.
3. **`bindings` says 6 devices, and there are 7 firmware configs.** The reference survey
   has no gate, so `gate-main.yaml` is validated and entity-diffed but never bound by the
   hardware switch. The gate node's binding path has never been exercised end to end.

**The `entities` line changed while this document was being written, and that is worth
recording rather than tidying away.** Earlier the same command reported
`WARN entities 26 of 27 references resolve` — `db.hold1 (loads.geyser.hold_entity)`, a
hold entity the hub named on a device that has no wall-switch inputs, which
`hardware-switch.md` §3.1 and §7 both list as an outstanding gap. It has since been closed
in `hub/veyviz_agent/site.py`: a `hold_entity` is now emitted only for a channel the survey
says has a wall switch, and where it does not, the engine derives the hold from the target
and checks the node's own entity list first. The reference count went 27 → 26 and the check
went WARN → PASS. `hardware-switch.md` §3.1 and §7 have since been rewritten to match, and
the message the tool prints for a hold that resolves to nothing was corrected with it: it
used to say such a load "will silently never be automated", which is the opposite of what
the hub does. `RuleEngine.is_held()` answers *not held* for an entity no node published, so
the load automates **unheld** — proven end to end before the wording was changed, by
building the reference house with `geyser` in `hub.automate` and watching
`geyser.morning_schedule` fire on `db.relay1` with zero `held` firings.

One documentation defect found while checking this: **`docs/hardware-switch.md` §2.3 said
`make hardware` runs `enable`. It does not.** The Makefile target is
`$(PY) tools/hardware_mode.py $(if $(ARGS),$(ARGS),status)` — it defaults to `status`, so
`make hardware` on this checkout prints the mode and exits 0 without flipping anything.
Resolved in favour of the target, not the doc: a bare `make hardware` must not write
`transport: real` into a site file because somebody typed the shortest thing in `make
help`. §2.3 and the target's own `##` line now both say `status` by default and
`ARGS=enable` to switch.

---

## 4. What is NOT proven

This is the section that makes the rest of the document worth reading. Nothing here is a
worry or a risk register entry — each item is something a reader might reasonably assume
from the green ticks above, and each one is false.

### 4.1 The firmware has never been compiled to a binary. Not once, not anywhere.

`make lint-firmware` runs `esphome config`, which resolves substitutions, applies component
schemas and validates. It stops there. `tools/entity_diff.py` then parses that *validated
YAML*, not a live `ListEntities` stream off a running node. Neither invokes the C++
toolchain, and neither does any other `make` target or CI job: the firmware job runs
`make firmware-toolchain`, a linter self-test, `make lint-firmware` and `make entity-diff`,
and stops.

**Exactly one path in this repository compiles, and it is the worst possible one.**
`tools/flash.sh` line 212 is `esphome run <config> --device <target>` — `run` validates,
**compiles**, and uploads in one step. So the first C++ build of this firmware will happen
with a board plugged into a laptop, at the moment somebody is trying to flash it, and a
compile error will present as a failed flash rather than as a failed build. That is the
wrong place to discover a lambda that does not type-check.

Attempting one here fails at the first fetch:

```
requests.exceptions.SSLError: HTTPSConnectionPool(host='github.com', port=443):
Max retries exceeded with url: /pioarduino/esp-idf/releases/download/v5.5.4/esp-idf-v5.5.4.tar.xz
(Caused by SSLError(SSLCertVerificationError(1, '[SSL: CERTIFICATE_VERIFY_FAILED]
certificate verify failed: self-signed certificate in certificate chain')))
```

Retried with the agent proxy's CA bundle exported through both `REQUESTS_CA_BUNDLE` and
`SSL_CERT_FILE`: identical failure. PlatformIO's own HTTP session does not honour them, so
the ESP-IDF toolchain cannot be downloaded and the build cannot start. This is an
environment constraint, not a firmware defect — but the consequence is the same, and it is
large:

- **Flash headroom is unmeasured.** The target is an ESP32-C3-MINI-1 with **4 MB flash and
  no PSRAM**, on the **esp-idf** framework, and ESPHome's default partition layout puts two
  OTA slots in that 4 MB. Nobody knows what any of the seven images weigh. The DB module
  carries two BL0940 instances, the gate node carries `rc522_spi` plus SPI, and the
  presence node carries `ld2410` + I²C + IR transmit *and* receive — those are the three
  candidates to overflow, and none of them has a number.
- **IRAM headroom is unmeasured.** Same reason. Nothing in the docs mentions IRAM at all,
  which is itself worth noticing: it is not a known-and-accepted risk, it is an
  unconsidered one.
- **`esphome config` passing does not mean the image builds.** Lambdas are the specific
  hazard. Every anti-creep filter, the 595/165 relay actions, the `ct_clamp` path, the
  `pulse_meter` NaN mapping and the tank-level derivations are lambda bodies that
  validation treats as opaque strings and the compiler treats as C++. A type error in any
  of them passes every gate in this repository.
- **Nothing verifies the OTA path fits.** `tools/flash.sh` is careful about *which* node it
  writes to and has never written to one.

**First action on hardware day, before anything else: run `esphome compile` for all seven
devices on a machine with unrestricted egress and record the flash and IRAM figures.** It
is the cheapest possible discovery of a problem that otherwise surfaces with an
electrician on a ladder.

### 4.2 No hardware has ever run any of this

Not a board, not a relay, not a sensor, not a phone, not a camera, not a hub on a
Raspberry Pi. Every one of the 2,121 tests runs against a model, a fake or a fixture.
Specifically:

- **No relay has closed.** Nothing in the hardware tooling commands a load and nothing in
  it should; `hardware_mode.py check` says so in its own epilogue, assembled from the
  checks that actually passed rather than written out in advance.
- **`aioesphomeapi` has never talked to an ESP32-C3 from this code.** `RealDeviceClient` is
  tested against a stand-in with that library's object shapes. The translation is tested;
  the wire protocol underneath is not, here or anywhere. It is the library Home Assistant's
  ESPHome integration uses, which is a reason to expect it works and not a substitute for
  trying it. It is also not installed — the one skipped test in the whole repository is the
  one that needed it.
- **The app has never talked to the hub.** All 335 app tests run against a `FakeHub`. The
  hub's real `/health`, `/entities`, `/diagnostics` and WebSocket protocol exist in `hub/`.
  The two have never been pointed at each other. This is the cheapest integration on the
  list and it needs an afternoon and a Pi.
- **The app has no native project.** No `App.tsx`, no `index.js`, no `android/`, no `ios/`.
  `npx react-native run-android` has nothing to do. That was a deliberate deferral (freezing
  a React Native version months before anyone builds an APK), but it means no APK exists and
  none of the nine device questions in `phase-5-review.md` §6 can be answered yet — the
  camera reading a QR code on a device already screwed into a wall box, what RSSI a real
  handset reports, signature capture, the share sheet, clip playback, reconnect on
  screen-off and WiFi-to-mobile handover, and whether the Malayalam strings fit.
- **The cloud has never been deployed.** The default `Notifier` is `LoggingNotifier`, which
  writes the delivery to the log *with the recipient in it* and reports success. A
  deployment that ships without calling `set_default_notifier()` has an escalation chain
  that escalates into a log file. There is no TLS, no secret manager, no object store for
  clips, no WireGuard server, and no payment processor. Every migration has only ever run
  on an empty database.
- **No hub has ever been backed up and restored for real.** The restore is tested
  (`test_backup_restores_to_a_replacement_hub`); the cluster holding every customer's
  backup has no backup policy in this repository at all.

### 4.3 The vision accuracy numbers are from coloured rectangles

`edge-vision/tests/test_accuracy.py`, run on this checkout:

```
NON-SCAN, SCORED PER BASKET AGAINST HAND-WRITTEN LABELS
  till_lane_clean          tp=0 fp=0 fn=0 precision=1.000 recall=1.000
  till_lane_nonscan        tp=3 fp=0 fn=1 precision=1.000 recall=0.750
  till_lane_clock_skew     tp=1 fp=0 fn=0 precision=1.000 recall=1.000
  till_lane_stream_gap     tp=0 fp=0 fn=0 precision=1.000 recall=1.000
  ALL FIXTURES             tp=4 fp=0 fn=1 precision=1.000 recall=0.800
```

The suite prints its own caveat immediately underneath, which is the right place for it.
The 0.750 is deliberate and worth noticing: `till_lane_nonscan.json` carries a
`known_limitations` block naming the one basket the system is expected to miss and why, so
the fixture reports 0.800 overall rather than the 1.000 it could have reported by leaving
that case out. A suite that scored itself 1.0 would be describing a system that does not
exist.

Those frames are **rectangles on a grey background**, drawn by `tests/fixtures/render.py`
and found again by a colour search in `tests/fixtures/detector.py`. There is no model, no
camera, no shop, no lighting, no motion blur, no hand, no trolley and no person anywhere
in that measurement.

What they do prove is real and worth having: the passes go through the actual
`CameraPipeline`, `IoUTracker`, `RuleEngine` and correlator, with occlusion, dropout,
stream gaps and spurious blobs in the detections, and the ground truth is hand-written into
the scene JSON *before* the pipeline runs. `precision=1.000` is a statement about the
correlator. It is not a statement about detection, and the detector is the dominant error
term in the real system.

**`precision 1.00` must not appear on a slide.** An accuracy claim from synthetic fixtures,
presented as a benchmark, is worse than shipping no benchmark: it ends the conversation
that has to happen instead, and the first customer discovers the truth by having a cashier
accused. `docs/phase-6-review.md` §0 lists the nine things that must be re-measured on real
footage; item 1 is a **500-basket labelled corpus from at least three shops**, and it does
not exist.

Also unproven, and not covered by any fixture: throughput (no latency, no fps, no thermals
on an RK3588), a busy counter (two lanes in one frame, a customer reaching across, a
trolley parked over the line), and the real false-positive rate — which is the only number
a shop owner cares about.

There is also no POS feed. `TillLane.ingest_basket()` is the door and nothing knocks on it.
Until a real till exports somewhere, the non-scan feature has a camera half and no till
half in production.

### 4.4 The KSEB tariff figures are secondary-sourced, and graded

`docs/kseb-tariff.md` §0 is unusually honest and should be read before any rupee figure is
shown to anybody. Every direct fetch of a primary source was blocked by the same egress
policy that blocks the firmware toolchain — `erckerala.org`, `kseb.in` and every news
domain returned HTTP 403, as did `example.com`, confirming the channel was closed rather
than the hosts being down. **Every figure in that document comes from web-search summaries
of tariff-calculator sites and news reports, not from the gazetted KSERC schedule.**

The document grades each claim A (structural, multiple sources agree), B (one
internally-consistent set of numbers) or C (sources irreconcilable). The structure is
Grade A. Several of the rupee figures are B. And **the fixed charges are Grade C and are
deliberately absent from the engine**: the five source claims found give single-phase monthly figures of
₹20–25, ₹40, ₹50–160, ₹65 and a ₹20–90 equivalent, and they cannot be reconciled. The
implementation therefore models fixed charge as a config lookup defaulting to `None`, and
when it is `None` the projection shows the energy-charge delta only and **labels itself**
"energy charge only — fixed charge not included".

That is the correct engineering answer and it is still a commercial problem: the number a
customer compares against their bill is the total, and this product cannot yet produce a
total. §11 of that document is the ordered must-verify list; item 1 (the 251–300 band rate,
₹6.40 vs ₹6.75) directly sets the slab-crossing delta, which is the headline number on the
Energy screen.

`slab_crossing_warning` is green. It proves the hub projects, crosses, warns in rupees and
**changes nothing itself**. It does not prove the rupees are right.

### 4.5 Things the gates structurally cannot see

- **The `.tsx` screens are never executed.** They are checked by `tsc` against the model
  types and by a source scan that fails the build on any hardcoded user-visible string.
  Nothing renders them. Whether the Malayalam strings *fit* on a 5-inch screen at the font
  scale a person who needs Malayalam is likely to have set is unknown and needs a device
  and a person.
- **`entity_diff.py` compares names, not values.** A CT wired backwards publishes a
  beautifully named negative number and every gate stays green.
- **The wall-clock linter does not cover `edge-vision/`.** `DEFAULT_ROOTS` in
  `tools/check_no_wallclock.py` is `("sim", "hub", "cloud", "tools")`, so the "124 file(s)
  clean" figure in §1 is 124 files out of four trees — the vision package's 13,883 lines are
  byte-compiled by `make lint` and never checked for an ambient clock read. Extending it
  needs `pipeline/clock.py` to carry the same `# noqa: wallclock` allowance `sim/` gets, or
  the adapter itself fails the lint.
- **The LLM proxy in the Phase 4 scope list was not built.** No `cloud/api/llm.py`, no
  `/v1/llm`, no provider-credential table — while `hub/veyviz_agent/llm.py` exists on the
  other side. Until it is written, any site wanting language features holds a provider key
  on a box in somebody's utility room.
- **`db.hold1` — closed during this review, and the shape of it is the lesson.** `site.py`
  used to give every relay channel a `hold<n>` entity, and a DB module has no wall-switch
  inputs. Nothing failed, and nothing would have: `RuleEngine.is_held()` answers *not held*
  for an entity no node published, so the geyser would have automated **unheld** — the
  reference the hub was carrying could simply never have been honoured. The first draft of
  this review, of `hardware-switch.md` §3.1 and of the preflight's own warning text all said
  the opposite (that the load would be treated as held and never automated), and all three
  were wrong in the same direction until somebody ran it: reference house, `geyser` in
  `hub.automate`, `geyser.morning_schedule` fires on `db.relay1`, zero `held` firings. **A
  diagnostic that names the wrong consequence sends an installer looking for the wrong
  symptom**, and a preflight that turned it into a hard `FAIL` would have refused the switch
  to real hardware on a house that was wired correctly. Both are fixed; the check is still
  the thing that found the phantom reference in the first place. Assume there are more of
  these, and that the preflight is where they will show up — but check what the hub does
  before writing down what the finding means.
- **No packet loss, no latency, no mDNS below the API.** WiFi is up or down with a real
  reconnect backoff, and nothing else. `LOCAL_LATENCY_BUDGET_MS` and the runbook's
  "under 300 ms (TCB)" are design values; the gap between LAN and tunnel latency — which is
  the entire justification for the LAN-first architecture — has never been measured.

---

## 5. The bench checklist for the first physical unit

Every number marked **(TCB)** — *to confirm on first bench unit* — across
`calibration.md`, `wiring-and-pinmap.md` and `runbook.md`, plus the compile and reachability
items above, gathered into one ordered list. Work through it top to bottom. The ordering is
deliberate: everything that can be done without mains is first, everything read-only comes
before anything is commanded, and the loads that can hurt someone are last.

### Stage 0 — before a board exists (needs only a machine with open egress)

| # | Item | Expected | How to settle it |
|---|---|---|---|
| 0.1 | **Compile all seven images** | builds clean | `cd firmware/devices && ../../.venv-esphome/bin/esphome compile <device>.yaml` ×7. §4.1 — nothing below matters if this fails. |
| 0.2 | **Flash size per image, against the OTA partition** | fits 4 MB with two OTA slots | Read the size table `esphome compile` prints. Record all seven. |
| 0.3 | **IRAM headroom per image** | fits | Same output. `presence`, `db_module` and `gate` are the three to watch. |
| 0.4 | `aioesphomeapi` installs and imports on the hub's interpreter | `library` check goes PASS | `pip install aioesphomeapi`, then `tools/hardware_mode.py check --mode real --offline`. |
| 0.5 | A real site API key replaces the template | `credentials` check goes PASS | `openssl rand -base64 32` into `firmware/packages/secrets.yaml`. One key per site. |

### Stage 1 — bare board, no mains (`wiring-and-pinmap.md` §10)

| # | Item | Expected | Why it is here |
|---|---|---|---|
| 1.1 | GPIO8 status LED wired **active HIGH**, no pull-up to 3V3 | as built | A board built to the old sheet has it backwards. |
| 1.2 | GPIO9 10 kΩ pull-down + BOOT button + 100 nF | fitted | The strapping resistor that matters. |
| 1.3 | GPIO2 pull-up fitted; no continuity to anything else | pass | |
| 1.4 | Nothing connects to GPIO11–GPIO17 | pass **by eye** | A schematic referencing GPIO11 passes CI and fails here. |
| 1.5 | 4.7 kΩ pull-up on every BL0940 MCU-RX line — GPIO10 **and** GPIO20 on a DB module, GPIO20 on a switch module | line idles high on a scope | Intermittent `unavailable` metering is this resistor until proven otherwise. |
| 1.6 | Every relay/contactor driver input and every ULN2803 input measures a pull-down to GND, unpowered | pass | |
| 1.7 | Gate node only: 10 kΩ pull-up on GPIO7 (RFID CS), measured | fitted | Without it the reader is driven by the ROM bootloader for 200 ms after every reset. |

### Stage 2 — first power-up, all loads disconnected

| # | Item | Expected | Why |
|---|---|---|---|
| 2.1 | **No relay clicks in the first second** | silence | **Highest-priority item on the whole list.** A click means a missing ULN pull-down or the unsequenced 595 OE̅ of `wiring-and-pinmap.md` §5.3.1 — the one open hardware item that can move a contact nobody asked to move. Stop and report; do not ship past it. |
| 2.2 | Node boots (status LED solid) and associates; enters download mode with BOOT held | both, or the board does not ship | |
| 2.3 | Hold BOOT 5 s: factory reset runs, node opens its AP; re-provision | pass | |
| 2.4 | `api_reboot_timeout: 0` really holds | node with no API client does **not** reboot | Stock ESPHome reboots after 15 min. If our line does not hold, every node reboots on a loop during a hub outage — exactly when they must be most stable. `hub_offline_wall_switch_still_works` asserts this in the simulator. |
| 2.5 | `ct_clamp` achieved sample rate, read from the boot log | design assumes ~4 kHz over 400 ms | If far below, the 20-cycle window is still fine but the RMS noise floor moves and `grid_voltage_deadband` (20 V) may need revisiting. |

### Stage 3 — relays and rails (still no mains loads)

| # | Item | Expected | How |
|---|---|---|---|
| 3.1 | Latching relay pulse width | **30 ms** (`relay_pulse`) | Reduce until the relay misses, take the reliable value + 50 %. |
| 3.2 | Two coils pulsed in one loop iteration | 5 V rail holds, no brownout | Pulse two channels with WiFi TX active; scope the 3V3 and 5 V rails. **This decides HLK-PM01 (3 W) vs HLK-PM03 (5 W).** |
| 3.3 | Bistable part's 25–30 ms pulse energy against the 5 V rail | holds | Same rig as 3.2. |
| 3.4 | Wall-switch to contact latency | ≈ **75 ms**; spec ≤ 100 ms | Scope the wall-switch contact against the relay coil. The loop period is what the firmware achieves, not what we specify. |
| 3.5 | Real wall-switch debounce, and whether the triple-flip window survives it | window works for a person, not for a bouncing contact | Measure several switches from Kerala's installed base — decades of different parts. Then set the window. |

### Stage 4 — metering, on grid mains or a pure sine source (`calibration.md` §1)

**Never calibrate on an inverter supply.** A modified-sine waveform makes the BL0940's RMS
voltage and active power untrustworthy by construction. Verify the bench supply once per
shift.

| # | Item | Expected | Why |
|---|---|---|---|
| 4.1 | **Config sanity, before anything else** | `legacy_mode` false; `resistor_one` < `resistor_two`; `resistor_shunt` matches the fitted burden | `esphome config <device>.yaml \| grep voltage_reference` should show **17158.920138936504** — confirmed on this checkout for `sw-living` and for both of `db-main`'s meters. Anything in the millions means the divider legs are swapped (≈ 3800× low). Anything near legacy's 33000 means `legacy_mode` was left default (1.92× error). Fix and reflash; do **not** absorb it into a gain. |
| 4.2 | **BL0940 CT burden equivalent** | **5 mΩ** (100 A : 50 mA into 10 Ω) | Measure the fitted burden and re-derive `meter_shunt_mohm`. The whole §1.0 calibration chain hangs off this one number. |
| 4.3 | Current offset after the two-point fit | `\|offset_I\|` ≤ **0.05 A** | Larger is a wiring or shielding fault (CT lead routed against a live conductor), and baking it into a constant hides it. |
| 4.4 | Every resulting `calibrate_linear` gain | within **0.9–1.1** | Outside that band the constant is compensating for a design mismatch, not a tolerance. Near 1.92 specifically means `legacy_mode`. |
| 4.5 | Anti-creep floors | load bank off → `current` exactly 0.0 A, `power` exactly 0.0 W; ~5 W LED lamp → `power` non-zero | `ANTI_CREEP_W = 1.0` / `ANTI_CREEP_A = 0.02` are design values. Every energy figure a customer sees depends on them. |
| 4.6 | Enclosure thermal rise, lid on, 2 kW for 10 min | ≤ **15 °C** above ambient | BL0940 internal-temperature register. |
| 4.7 | Warm-up drift, repeat P2 at end of session | ±0.5 % | |
| 4.8 | DB module: run the whole sequence **twice**, meter A and meter B | both pass | Separate chips, separate UARTs, separate CTs. A shared result is not a result. |

### Stage 5 — grid sense, DB module only (`calibration.md` §1.9)

| # | Item | Expected |
|---|---|---|
| 5.1 | `grid_voltage` accuracy against a reference analyser | **±2 V** after calibration |
| 5.2 | `grid_frequency` against the reference | ±0.05 Hz |
| 5.3 | One opto pulse per mains cycle | **50 pulses/s at 50 Hz**. Back-to-back optos → set `grid_zc_pulses_per_cycle: 2.0`, nothing else changes. |
| 5.4 | Mains-loss detection latency | ≤ **200 ms** to `grid_voltage = 0.0`; the 60 ms `pulse_meter` timeout should show on `grid_frequency` first |
| 5.5 | **Zero, not unavailable**, with the grid side dead | `grid_voltage` publishes exactly `0.0` |
| 5.6 | **Modified sine, both halves** | `meter_a_voltage` and `meter_a_power` go `unavailable`; `meter_a_current` keeps publishing a number. A unit that goes fully silent has a bug; a unit that reports a confident voltage has a worse one, and that would be a *firmware* change, not a hub one. |

### Stage 6 — sensors

| # | Item | Expected |
|---|---|---|
| 6.1 | Real JSN-SR04T behaviour outside 20–400 cm and in a real tank | Does it return nothing, or a wrong-but-plausible distance? Multipath off tank walls, foam, condensation on the transducer. How many samples does the median filter actually need? |
| 6.2 | LD2410 gate thresholds and margins | margin **+15**, floors **20/25** — confirm against the first ten real rooms and revise **centrally**, not per site |
| 6.3 | Absence delay | **30 s** lighting rooms / **120 s** bedrooms, against real installs |
| 6.4 | Radar part confirmed | LD2410C (9 gates × 0.75 m). If the **LD2412** ships instead it is 14 gates × 0.5 m and the whole gate table is rebuilt — procedure unchanged |
| 6.5 | `illuminance` against a reference lux meter at three levels | ±10 % or ±10 lx, whichever is larger, at the 300 lx point |
| 6.6 | IR transmit reach and reliability, **both halves** | the AC responds, **and** the LD2410's 10 Hz UART stream does not drop frames during a ~100 ms Coolix send |

### Stage 7 — mechanical and enclosure

| # | Item | Expected |
|---|---|---|
| 7.1 | Switch module dimensions and depth | 47 × 46 × 20 mm, needs ≥ 25 mm clear depth. Fit one into a real 3M and a real 4M box with existing wiring pushed back. |
| 7.2 | DB enclosure width | 4M budgeted, may become 6M with the second BL0940 and the antenna gland. Build one and measure. |
| 7.3 | GPIO11 bonding on the MINI-1 | Assumed **not** bonded out and treated as unusable regardless. Read the module datasheet. |
| 7.4 | ESP32-C3 SMPS hold-up time through a supply cut | Decide whether a supercap is needed for a clean shutdown, and whether any state must persist across it. |

### Stage 8 — the checks that need the house (`hardware-switch.md` §6, in this order)

| # | Item |
|---|---|
| 8.1 | `make lint-firmware && make entity-diff` before you trust any name. If firmware and simulator disagree, **the firmware is right and the simulator changes.** |
| 8.2 | `tools/hardware_mode.py check --mode real --offline --against firmware` on the bench. Everything except `reachability` must pass before you drive. |
| 8.3 | On site, hub **not** started. Power the nodes. `make hardware ARGS=enable`. Expect seven PASS lines. Reachability failures are cheapest to fix here. |
| 8.4 | Read-only verification, hub still detached: `grid_voltage` reads mains (`0.0` means the supply is out, whatever the customer is telling you); `tank_distance` inside 20–400 cm; each presence node moves when you do. |
| 8.5 | **The wall switch, with the hub still off.** Flip every automated rocker and watch the load. This is the product's loudest promise and it must hold before the hub exists. |
| 8.6 | **Relay channel type matches the label and the config.** There is **no firmware check for this** — a geyser on a switch-module channel boots and works. A heating load, a motor load or an uncontrolled socket on a switch module is a **fail**, fixed by moving the point to the DB module, not by editing a config. |
| 8.7 | Utility node: lift the tank high float by hand and confirm the contactor drops out **with the node's WiFi pulled**. The mechanical backstop must work with no firmware in the path. |
| 8.8 | Start the hub. Command **one light**, in a room you are standing in. Not a fan, not the AC. |
| 8.9 | Geyser and pump last, with someone at the DB: a dry-run lockout on the pump, and both loads coming back **off** after a supply cut. |
| 8.10 | End-to-end latency, LAN and tunnel, measured from a phone on the customer's router. The LAN-first architecture is justified by that gap and the gap has never been measured. |
| 8.11 | CT arrows toward the load; both clamps clicked shut; leads not coiled around live conductors. Photograph the finished DB with the cover off and the labels visible, and attach it to the job record. |
| 8.12 | Pump-alarm thresholds from the site: pump running > 15 min with < 5 % level rise; `tank_distance` unavailable > 30 min. |
| 8.13 | Relay lifetime and wear. Bistable relays are rated in cycles and a fan on a hub schedule sees far more per day than a human would produce. Decide whether cycle counting goes on the device (it is measurement, so it is permitted) and what the replacement threshold is. |

If anything from 8.3 onward is wrong, `tools/hardware_mode.py disable` puts the hub back on
simulated devices in one command and leaves every board running.

---

## 6. The open decisions a human still owns

None of these can be closed by writing code. Each needs somebody to choose, and several
have money or law attached.

### Hardware and BOM

1. **Switch-module current sense: shunt or internal CT.** Undecided. A shunt is smaller; a
   CT keeps the sense side off the mains reference. Decides item 4.2 above.
2. **HLK-PM01 (3 W) or HLK-PM03 (5 W).** Decided by bench item 3.2.
3. **DB enclosure: 4M or 6M.** Decided by 7.2, and it changes the survey's free-DIN-width
   question and therefore the quote.
4. **LD2410C or LD2412.** Changes the entire gate table in `calibration.md` §2.
5. **The 595's `oe_pin`.** `wiring-and-pinmap.md` §5.3.1 marks this **"must be closed before
   the first production board"**. The recommended fix is one line (`oe_pin: GPIO0`, which is
   spare on that device type) plus a 10 kΩ pull-up on the board. Until then the ULN2803
   input pull-downs are the only defence and they lose to an actively-driven output. This is
   a board-revision decision, not a firmware one.

### Commercial and legal

6. **The gazetted KSERC schedule.** Somebody with open network access must fetch the four
   documents listed in `kseb-tariff.md` §0 and work through the §11 must-verify list. Until
   then the product cannot show a customer a bill total, only an energy-charge delta with a
   disclaimer. This is the difference between an Energy feature and a demo.
7. **Whether to sell the non-scan feature at all before the 500-basket corpus exists.**
   `phase-6-review.md` §0 sets the bar: basket-level precision ≥ 0.95 with the review
   workflow in front of it, per shop, before any commercial terms are agreed. Below that,
   `advisory_only` stays on and the product names nobody.
8. **Coming out of advisory mode is a signed decision, per site.** A confirmed incident
   names a person, and the shipped tuning example records that the owner was briefed in
   writing. Somebody owns that conversation.
9. **`correlation_window_s = 3.0` and `tolerance_items = 0`.** There is no setting safe in
   both directions: too tight accuses an innocent cashier over clock drift, too wide
   silently absorbs the fraud the product is sold to catch. 3.0 s has never been swept
   against real data. `tolerance_items = 1` looks like caution and is the setting that turns
   the feature off, because one item per basket is the commonest shape sweethearting takes.
10. **Face-based attendance.** Needs a face detector, alignment, an embedding model, a
    per-site gallery of **consenting** staff, and a legal review of holding biometric data.
    `NullIdentityMatcher` — timed punches for a human to name, no biometric data at all — is
    the correct behaviour for every site that has not enrolled a gallery, and shipping only
    that is a legitimate choice, not a placeholder.
11. **Clip retention.** What the customer is actually promised, the bucket, the lifecycle
    policy and the signed-URL expiry. Not a code decision.
12. **Payments and tax.** The biller produces invoices and totals; nothing takes money and
    tax is not modelled.

### Architecture and deployment

13. **The LLM proxy** (`phase-4-review.md` §7). Build it, or accept that any site wanting
    language features holds a provider API key on a box in a utility room. It is the one
    unbuilt scope item with a security argument behind it.
14. **The notification gateway.** Highest-consequence deployment item in the repository:
    without `set_default_notifier()`, the escalation chain escalates into a log file and
    reports success.
15. **WireGuard.** The registry stores peers and a revocation window; it does not run a
    server. Revoking a peer must trigger a reload of the running interface, and that must be
    proven, **before** technician access is sold.
16. **The entitlement model.** The app has three shells and no root that picks between
    them, because the field that would decide — which product line an account holds — does
    not exist on the hub or the cloud. Inventing it in the phone client would put policy in
    the window, which the architecture forbids. Somebody must decide where it lives.
17. **The React Native version and the native project.** Generating `android/` and `ios/`
    freezes an RN version; it has to happen before an APK exists.
18. **`aioesphomeapi` as a declared dependency**, and where — the hub's container or
    `requirements-dev.txt`.
19. **The gate product.** `gate-main.yaml` validates, the gate node's entities match, and
    `gate_photocell_reopens_barrier` passes — but the reference survey has no gate, so the
    gate is never bound by `hardware_mode`, and the tag-authorisation policy that would make
    an end-to-end gate scenario meaningful does not exist. Do not quote the gate product
    against this repository without deciding who writes that policy.
20. **`RetailEventKind` folded into `EventKind`.** Two enums for one concept, serialising
    identically, both tested. It works today and it will rot.

---

## 7. Reproducing all of this

```bash
make install-all                 # python + cloud + node dependencies
docker compose up -d postgres && make cloud-db

make check                       # everything CI runs, cheapest answer first
make coverage                    # the floors, per tree and per contract module
make sim                         # 20 scenarios, 314 assertions, virtual time
make mutation                    # proof the safety scenarios can go red
make entity-diff                 # firmware entity names vs the simulator's manifest

PYTHONPATH=edge-vision:edge-vision/tests \
  python3 -m pytest edge-vision/tests/test_accuracy.py -q -s   # prints the table AND its caveat
python3 tools/hardware_mode.py check --mode real --offline --against firmware
```

And the one command this repository cannot run, which is where hardware day starts:

```bash
cd firmware/devices && ../../.venv-esphome/bin/esphome compile sw-living.yaml
```

---

## 8. The honest summary

What you are buying if you build hardware against this: a complete, deterministic,
well-gated software stack whose safety rules are enforced at construction time rather than
by review, whose scenarios are proven able to fail, whose multi-tenant isolation is the
database's rather than the application's, and whose control path provably does not traverse
the cloud. That is a real asset and it is unusual.

What you are not buying: any evidence that it works. Seven firmware images that have never
been compiled, a transport library that has never been installed, a relay that has never
closed, a phone client with no phone project, a cloud that has never been deployed, a
vision feature measured on rectangles, and a tariff engine sourced from bill-calculator
websites.

The gap between those two paragraphs is closed by one bench unit and about a week. §5 is
the week.
