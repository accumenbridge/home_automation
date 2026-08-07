# `hub/ha_config/` — the Home Assistant instance the agent runs inside

Home Assistant is the host, not the brain.

| It owns | We own |
|---|---|
| ESPHome native-API connections, mDNS discovery, node adoption | Every decision about when a load should be on |
| The entity registry and recorder history | The energy series, appliance baselines, alert history (`store.py`) |
| The local dashboard and the mobile app's push transport | What is worth pushing, and the two-per-month cap (`notify.py`) |
| TLS and auth on the LAN | The local API the app actually commands through (`api.py`) |

Everything in the right-hand column is `hub/veyviz_agent/`, which HA loads as a
custom integration. It has no Home Assistant imports in it: every module is
developed against `sim/` at a month of virtual time a second, and a dependency
on HA would drag an event loop and a config-entry lifecycle into a unit test
about slab arithmetic.

## Files

| File | What it is |
|---|---|
| `configuration.yaml` | The base instance. Short on purpose — see below. |
| `packages/veyviz.yaml` | Where the agent is pointed at the install survey and its store. |
| `automations.yaml` | **Empty, and it stays empty.** The file says why at length. |
| `scripts.yaml`, `scenes.yaml` | Empty, with the reasoning in each. |
| `themes/veyviz.yaml` | One theme. Carries a distinct colour for any figure the hub has labelled `ESTIMATED`. |
| `secrets.example.yaml` | Copy to `secrets.yaml` per site. Never committed. |

## Why there are no automations here

Because a rule in `automations.yaml` is a rule that:

- **cannot be tested** — the simulator can drive `veyviz_agent`; it cannot drive
  an HA automation, so a rule written here ships unexercised;
- **cannot be refused** — the rule engine will not automate a socket or a pooja
  lamp, enforced at load time against what the survey says each relay actually
  drives, and an automation here goes around that check;
- **cannot be explained** — "why did the light come on" is answered from the
  engine's firing log, and a rule that fired here appears in neither that nor
  the monthly report.

The supported way to automate a load is one line in the survey:

```yaml
hub:
  automate: [light_living, fan_living]
```

`site.py` turns that into exactly the policy-table rules for those loads, and
raises at commissioning if one of them is a load the table refuses.

## Bringing a site up

1. `cp secrets.example.yaml secrets.yaml` and fill it in.
2. Put the install survey at `/config/survey.yaml`. It has the same shape as
   `sim/world/houses/default.yaml` — rooms with their depths and adjacencies,
   loads with their kinds and ratings, devices with their channels — because
   that file *is* an install survey, and the hub commissions itself from it with
   `veyviz_agent.site.build_agent()`.
3. Adopt the nodes from the ESPHome dashboard. The agent takes whatever entity
   lists they publish; nothing here enumerates devices statically, so a house
   that gains a switch module does not need a file edit and a restart.
4. Start HA. `veyviz.site` logs at info what it commissioned, and — as loudly —
   what it declined to: an AC with no meter on its circuit is not controlled,
   because infrared is one-way and the meter is the only evidence a command
   landed.

## Killing the hub is a supported state

Stop HA and the nodes keep running. The wall-switch reflex is a GPIO edge to a
relay on the same chip and never involves this machine;
`sim/scenarios/hub_offline_wall_switch_still_works.yaml` proves it with no
controller attached at all, and `tools/mutation_check.py` proves that scenario
goes red when the reflex is made to depend on a hub connection.
