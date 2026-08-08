# Veyviz — The simulated-to-real switch

**Audience:** the engineer throwing the switch for the first time on a site, and
anyone reviewing the claim that the same code runs against a simulated house and
a real one.

Everything in this repository is developed against `sim/`. The promise attached
to that — the one the whole Phase 1 harness exists to keep — is that going to
real hardware changes **no source file**. This document says exactly what it
does change, how to do it, what the preflight can prove without a house, and
what it cannot prove at all.

---

## 1. What the switch actually is

There is no `if simulated:` anywhere. The seam is older than this tool and it is
one line of Phase 1:

```python
# hub/veyviz_agent/agent.py
def attach(self, world=None, clients=None): ...
```

The agent is *handed* a dictionary of `{device name: client}` and has no way to
ask where they came from. Two things fill it:

| Mode | Who fills it | What a client is |
|---|---|---|
| `simulated` | `sim/harness.py` → `Harness._connect_clients()` | `sim.esphome_api.APIClient` onto an in-process `APIServer` |
| `real` | `tools/hardware_mode.py` → `build_clients()` | `RealDeviceClient` onto an `aioesphomeapi` connection to an ESP32-C3 on the LAN |

Both present the same eleven methods, and the agent calls exactly those eleven
and no others: `connect`, `disconnect`, `connected`, `list_entities`,
`on_state`, `on_connection_change`, `state_of`, `send_command`,
`switch_command`, `execute_service`, `states`.

So the switch is **which factory fills that dictionary**, and that is a
configuration lookup. `tools/hardware_mode.py` is where the lookup lives, and it
is the only place in the tree that knows both class names.

### 1.1 The evidence, not the assertion

`hardware_mode.py check` fingerprints every `.py`, `.sh` and `.yaml` under
`sim/`, `hub/`, `tools/`, `cloud/` and `firmware/`, plans the device set in both
modes, and fingerprints again:

```
  PASS   switch        all 6 devices flip sim.esphome_api.APIClient -> tools.hardware_mode.RealDeviceClient
      167 source files, fingerprint 855eb4e64c09bbce
      identical fingerprint after planning both modes: nothing was written
```

`tools/tests/test_hardware_mode.py::test_flipping_the_mode_writes_no_source_file`
does the stronger version: it actually flips the mode real → simulated → real
and demands the same digest afterwards. And
`test_the_fingerprint_would_notice` writes one scratch file into `tools/` to
prove the digest can move at all — a fingerprint that cannot change is not
evidence of anything.

---

## 2. Throwing it

```bash
make hardware                     # writes transport: real, then runs the preflight
tools/hardware_mode.py status     # what mode, chosen by what
tools/hardware_mode.py devices    # the binding table, per device
tools/hardware_mode.py check      # the preflight on its own
tools/hardware_mode.py disable    # straight back to simulated
```

`disable` is instant and total: it rewrites one key in one file. Nothing on the
boards changes, no firmware is touched, and the devices carry on doing what they
were doing — the wall-switch reflex was never the hub's to begin with.

### 2.1 Where the mode comes from, in order

| Precedence | Source | Use it for |
|---|---|---|
| 1 | `--mode` on the command line | one run, never persisted |
| 2 | `VEYVIZ_TRANSPORT` in the environment | a container, a CI job |
| 3 | `transport:` in the site file | **the per-install answer.** What `enable` writes |
| 4 | `hub.transport:` in the install survey | a site that would rather keep one document |
| 5 | nothing | **simulated** |

The default is the harmless one on purpose. A tool that guessed "real" from a
missing file would try to command a house on the strength of an absence.

Every command prints which source won, because *"why is it still in
simulation"* is otherwise a twenty-minute question:

```
  transport   real (from deploy/site.yaml)
```

### 2.2 The site file

`deploy/site.yaml` by default; `VEYVIZ_SITE_CONFIG` moves it. It is per-install
data — the same class of thing as `firmware/secrets.yaml` — and it is not a
source file. Add `deploy/` to `.gitignore` on a real deployment: the addresses
in it describe a customer's LAN.

```yaml
transport: real
nodes:
  sw_living: {address: 192.168.1.41}      # DHCP reservation, mesh with no mDNS
  utility:   {address: 192.168.1.44, port: 6053}
```

`nodes:` is optional and usually empty. Without it every device is dialled at
the `.local` name its own firmware advertises — read out of
`firmware/devices/*.yaml`, never guessed from a filename, for the same reason
`tools/flash.sh` refuses to guess an OTA target: `veyviz-gate-main` and
`veyviz-db-main` are one keystroke apart and one of them opens a barrier.

Override an address when mDNS does not cross the customer's mesh, which is most
houses with an extender.

### 2.3 The make target

`make hardware` is one line, and by default it is `status`:

```make
.PHONY: hardware
hardware: ## Simulated/real transport: status by default, ARGS=enable to switch
	$(PY) tools/hardware_mode.py $(if $(ARGS),$(ARGS),status)
```

**A bare `make hardware` reports and changes nothing.** That is deliberate:
throwing the switch writes `transport: real` into the site file, and a target
that did that because somebody typed the shortest thing in `make help` would be
a house commanded over a transport nobody chose. Any subcommand goes through
`ARGS`:

```bash
make hardware                              # which transport is selected, and from where
make hardware ARGS=check                   # the preflight, without writing anything
make hardware ARGS=enable                  # throw the switch, then preflight
make hardware ARGS="check --offline --bench"
```

`enable` writes the mode and then runs the preflight, so it flips the switch and
immediately reports what an installer still has to fix. It exits non-zero until
the site is genuinely ready — on a bench with no house that is the correct
answer, and `--offline --bench` is how you say so out loud rather than by
weakening the check.

What CI should run is `pytest tools/tests`, not `make hardware`: the tests
assert the whole mechanism — mode selection, bindings, entity names, the
config-only flip, the hub attaching to the real transport — without needing a
house, and `make hardware` on a build machine could only ever fail.

### 2.4 The binding table

```
  device           type       transport                              endpoint
  sw_living        switch4    tools.hardware_mode.RealDeviceClient   veyviz-sw-living.local:6053
  sw_bed1          switch4    tools.hardware_mode.RealDeviceClient   veyviz-sw-bed1.local:6053
  db               db_module  tools.hardware_mode.RealDeviceClient   veyviz-db-main.local:6053
  presence_living  presence   tools.hardware_mode.RealDeviceClient   veyviz-presence-living.local:6053
  presence_bed1    presence   tools.hardware_mode.RealDeviceClient   veyviz-presence-bed1.local:6053
  utility          utility    tools.hardware_mode.RealDeviceClient   veyviz-utility-pump.local:6053
```

The left column is the survey's name for the device; the right is a board in the
house. The map between them is by **type first, then name**: a survey device of
type `utility` binds to the one firmware config of that type, and where a type
has several (`switch4` has two), the survey name must match the file stem with
hyphens (`sw_living` → `sw-living.yaml`). Anything ambiguous is a question, not
a guess — the tool names the device, lists the candidates, and stops.

---

## 3. What the preflight checks

Seven checks, in the order a failure blocks the next thing you would do.

| Check | Passes when | A failure means |
|---|---|---|
| `mode` | the configuration selects the transport you asked for | you have not run `enable`, or something upstream is overriding it — the line says which |
| `bindings` | every survey device maps to one firmware config and one node | a device in the survey that nothing was ever flashed for, or two candidates and no name match |
| `switch` | the flip changes configuration and nothing else | this tool wrote to the tree while deciding a mode. Stop; the project's central claim is in question |
| `entities` | every entity name the hub uses exists on the node that must publish it | the hub will read `UNAVAILABLE` from that name forever. See §3.1 |
| `credentials` | the site's API key resolves, is 32 bytes, is not the template | the hub and the boards would hold different keys, and every noise handshake fails |
| `library` | `aioesphomeapi` imports on the interpreter that will run the hub | real mode has no transport at all. `pip install aioesphomeapi` |
| `reachability` | every node answers on tcp/6053 | §3.2 |

### 3.1 `entities` — the failure that looks like nothing at all

This is the check that matters most on switch-over day, because it is the one
real-mode failure with no symptom. A hub reading an entity no node publishes
does not crash and does not log an error: it reads `UNAVAILABLE` forever and
reports a working house as unknown. Where the entity is a manual hold the
silence runs the other way, which is worse: `RuleEngine.is_held()` answers *not
held* for a key the node never published — `return key in entities` on the
unknown branch, and `Guardian._held()` delegates to it — so the load is not
frozen, it is automated with no hold at all, and the wall-plate hold the
reference was supposed to honour cannot stop it.

So the check walks the *commissioned* config — `veyviz_agent.site.site_config`
itself, called here, not a reimplementation of it — and resolves every
`device.entity` string in it against the manifest for that device's type.

By default it checks against the simulator's manifest, which is fast.
`--against firmware` compiles the real ESPHome configs and checks against those,
which is authoritative and takes about 0.7 s a type. `tools/entity_diff.py`
separately proves the two sets are identical, and `make check` runs it, so the
fast path is not a shortcut around the truth.

**The reference house resolves clean:**

```
  PASS   entities      all 26 references resolve against the simulator's manifest
```

It did not always. `site.py` used to give *every* relay channel a `hold<n>`
entity, and a DB module has no wall-switch inputs — nothing in a distribution
board does — so the geyser's binding named `db.hold1`, which no node publishes:

```
  WARN   entities      26 of 27 references resolve
      db.hold1 (loads.geyser.hold_entity): no db_module entity is called 'hold1'
```

That was fixed where it belonged, in `hub/veyviz_agent/site.py`: a `hold_entity`
is named only for a channel the survey says has a wall plate (`wall_switch:
true`), and everywhere else the engine derives the hold from the target and
checks it against the entity list the node actually published — a check a
hard-coded name skips. `hub/tests/test_integration.py::test_the_hub_names_no_
hold_channel_the_node_does_not_publish` holds it fixed from the hub's side,
against a live attach rather than a list written in the test.

A hold reference that still resolves to nothing is a warning while nothing
automates that load, and a **failure** once the survey adds it to
`hub.automate` — not because the load would freeze (it would not; see above)
but because the hub would then be switching a channel whose hold names nothing,
and the customer's "leave this alone" could not stop it.

### 3.2 `reachability` — the only check that needs the house

Nothing is faked here. With `--offline` it is SKIPPED and says so loudly; without
it, every node is genuinely dialled, and the ones that do not answer are named:

```
  FAIL   reachability  2 of 6 node(s) did not answer
      utility          veyviz-utility-pump at veyviz-utility-pump.local:6053: the name does not
                       resolve -- the node never joined this WiFi, or this machine has no mDNS
                       for .local names
      db               veyviz-db-main at 192.168.1.43:6053: timed out -- the address resolves
                       but nothing answered
```

The three answers are different problems and are never collapsed into
"unreachable":

| What you see | What it is | Next move |
|---|---|---|
| does not resolve | the node never joined this WiFi, or this machine has no mDNS | check the AP's client list; try an IP in `nodes:`; `tools/flash.sh <device> --usb` if it never provisioned |
| timed out | the address resolves, nothing answered | node powered off, on the other band, or on a guest VLAN |
| connection refused | something is there, and it is not the ESPHome API | wrong address in `nodes:`, or you are looking at the router |

Read this list with `docs/runbook.md` §0.2 next to it: `wifi_signal` worse than
−75 dBm is a radio problem wearing a costume, and no amount of retrying fixes it.

---

## 4. What real mode is, in code

`RealDeviceClient` in `tools/hardware_mode.py`. It is deliberately small, and
three of its behaviours are copied from the simulated client rather than
invented, because a divergence in any of them would make every scenario a lie:

* **A drop invalidates the cache.** Every entity goes to `UNAVAILABLE` — the
  same sentinel object, not a second one that would compare unequal. From the
  hub's side of the wire a radio drop and a power loss are indistinguishable,
  and that discrimination decides whether it believes a 3 kW element is drawing
  current. Rule 3 of `architecture.md` holds on this side too.
* **A missing state is `UNAVAILABLE`, never zero.** ESPHome signals an invalid
  reading with a NaN and the `missing_state` flag; it arrives as the sentinel.
* **The connection is pinned to the node it expected.** `expected_name` is
  passed on every connection, so a board that answers a `.local` name after a
  DHCP reshuffle or a factory reset is refused rather than commanded.

Commands go out on their own domain's call — `switch_command`, `button_command`,
and so on — because the native API has no generic "set state". An entity the
node did not enumerate is an error naming the device and listing what it does
have; a command to a disconnected client is refused rather than queued, for the
reason `agent.command` gives: a light that switches itself on when the network
returns is worse than one that never switched.

---

## 5. What is proven, and what is not

### Proven without hardware, by `tools/tests/test_hardware_mode.py`

53 tests; the one that is skipped needs `aioesphomeapi` present and only checks
that the library's class names are the ones transcribed here.

* The configuration selects the real transport, and the precedence order holds.
* Flipping the mode changes no source file — fingerprinted, both directions.
* Every device flips; the device set, types and entity expectations do not.
* **The hub attaches to the real transport.** A real `VeyvizAgent`, built from
  the reference survey, enumerates entities off `RealDeviceClient`, receives a
  pushed reading through its own fan-out, and commands a relay — the production
  path with only the socket replaced.
* Every entity the commissioned hub names exists on the node that must publish
  it, against the simulator's manifest and against the compiled firmware.
* A missing device produces one line naming device, node and address — not a
  traceback, at any layer, including the CLI.
* `UNAVAILABLE` is the same object in both transports; a drop invalidates every
  cached reading; a missing state is never zero.
* The template API key is refused on a real site.

### NOT proven, anywhere

* **That `aioesphomeapi` talks to an ESP32-C3 correctly.** The tests drive
  `RealDeviceClient` against a stand-in with that library's object shapes. The
  translation is tested; the wire protocol underneath is not, here or anywhere
  in this repository. It is the library Home Assistant's ESPHome integration
  uses, which is the reason to trust it and not a substitute for trying it.
* **That any relay closes.** Nothing in this tool commands a load, and nothing
  in it should. See §6.
* **That the entity *values* are right.** `entities` checks names. A CT wired
  backwards publishes a beautifully named negative number; that is
  `docs/calibration.md` §1.8, not this.
* **Reconnect behaviour on a real drop.** `enable_auto_reconnect()` hands the
  job to `aioesphomeapi`'s own `ReconnectLogic`, which is what Home Assistant
  runs. The simulated client reproduces that backoff and `wifi_drop_60s` covers
  the hub's *reaction* to a drop; nothing has yet dropped a real board.
* **Anything at all, when `reachability` was skipped.** The epilogue says so in
  those words, assembled from the checks that actually passed rather than
  written out in advance, so a warning cannot be quietly promoted to a proof.

---

## 6. First contact with real hardware — the safe order

Do these in order. The ordering is the point: everything read-only happens
before anything is commanded, and the loads that can hurt someone are last.

1. **Site key.** `openssl rand -base64 32` into
   `firmware/packages/secrets.yaml`. One key per site; the hub reads the same
   file, so the two cannot drift apart.
2. **Flash on the bench**, not up a ladder: `make flash DEVICE=sw-living`, and so
   on. First flash is USB; `tools/flash.sh` handles the rest.
3. **Prove the names before you trust them:** `make lint-firmware && make
   entity-diff`. If the firmware and the simulator disagree about an entity
   name, the firmware is right and the simulator changes.
4. **Preflight with no house attached:**
   `tools/hardware_mode.py check --mode real --offline --against firmware`.
   Everything except `reachability` must pass here, on a bench, before you drive.
5. **On site, hub not started.** Power the nodes. `make hardware`. Expect seven
   PASS lines. Fix reachability failures here — this is the cheapest moment.
6. **Read-only verification, hub still detached.** From
   `docs/calibration.md` §1.8 and §3: `grid_voltage` at the DB reads mains
   (`0.0` means the customer's supply is out, whatever they are telling you);
   `tank_distance` is inside 20–400 cm; each presence node moves when you do.
7. **The wall switch, with the hub still off.** Flip every automated rocker and
   watch the load. This is the product's loudest promise and it must hold before
   the hub exists — `hub_offline_wall_switch_still_works` says so in the
   simulator; the house has to say it too.
8. **Start the hub. Command one light.** Not a fan, not the AC: a light, in a
   room you are standing in.
9. **Geyser and pump last, with someone at the DB.** Confirm the two behaviours
   the customer will otherwise report as faults: a dry-run lockout on the pump
   (`docs/runbook.md` §3), and both loads coming back **off** after a supply cut.
   They are on fail-open relays with `ALWAYS_OFF` restore. That is deliberate,
   it cannot be configured away, and §18 of the install survey says you told the
   customer so.

If anything in 5–9 is wrong, `tools/hardware_mode.py disable` puts the hub back
on simulated devices in one command and leaves every board running.

---

## 7. Known gaps, honestly

| Gap | Consequence | Where it belongs |
|---|---|---|
| ~~`db.hold1` — the hub names a hold channel the DB module does not have~~ | **closed.** `site.py` names a hold only for a channel with a wall plate; §3.1 | `hub/veyviz_agent/site.py` |
| `aioesphomeapi` is not in `requirements-dev.txt` | `library` fails on a fresh checkout in real mode | a dependency decision, taken with the hub's container |
| Real mode runs from the repository, so `sim/` is importable in production | not a defect — nothing in `hub/veyviz_agent` imports it, which `test_hub_never_imports_sim` still enforces — but a hub shipped as a container by the HA path uses HA's own ESPHome connections instead of this transport | see `hub/ha_config/README.md` |
| The checked-in `firmware/*/secrets.yaml` are the example ones | every bench in this repo shares one API key | fill them in per site; `--bench` acknowledges it for a board that is not going into a house |
| No node has ever been reached by this code | §5, in full | a commissioning, not a test run |
