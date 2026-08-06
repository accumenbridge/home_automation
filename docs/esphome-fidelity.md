# ESPHome fidelity audit — simulator vs. real firmware

Audit of `sim/esphome_api.py` and `sim/devices/base.py` against real ESPHome, ahead of the Phase 2
acceptance test that diffs `APIServer.entity_manifest()` against the entity list produced by
compiling the real ESPHome YAML.

## How this was verified, and what "verified" means here

`https://esphome.io` is **not reachable from this sandbox** — the agent proxy returns
`403` on `CONNECT` for that host. Every claim below was therefore checked against the
**authoritative sources on GitHub**, which are reachable, and the corresponding live doc URL is
given alongside so a human can confirm:

| Source | What it is | How it was read |
| --- | --- | --- |
| `esphome/esphome-docs` branch `current`, path `src/content/docs/…` | the exact MDX that renders esphome.io | `https://raw.githubusercontent.com/esphome/esphome-docs/current/src/content/docs/<path>.mdx` |
| `esphome/esphome` branch `release` (= **2026.7.4**) | the shipping firmware source | `https://raw.githubusercontent.com/esphome/esphome/release/<path>` |
| `esphome/esphome` branch `dev` (= **2026.8.0-dev**) | next release | same, `dev` |
| `esphome/aioesphomeapi` branch `main` | the hub-side client Home Assistant uses | `https://raw.githubusercontent.com/esphome/aioesphomeapi/main/<path>` |
| `espressif/esp-idf` branch `master` | ESP32-C3 pin facts | `https://raw.githubusercontent.com/espressif/esp-idf/master/<path>` |
| `espressif/esptool` branch `master` | ESP32-C3 boot-strapping facts | `https://raw.githubusercontent.com/espressif/esptool/master/<path>` |

Where `release` and `dev` differ, that is called out. Where something could not be verified, it is
marked **UNVERIFIED** rather than guessed.

> **Version drift, and it matters.** `sim/devices/base.py:50` pins
> `ESPHOME_VERSION = "2025.5.0"`. Current stable is **2026.7.4**
> (`esphome/const.py:7` on branch `release`). Between those two releases ESPHome removed
> password authentication from the native API (2026.1.0, per the comment on
> `AuthenticationRequest` in `api.proto`) and changed how the entity key is derived
> (2026.8.0-dev). Phase 2 must pin one real version and the simulator must report the same string,
> or the manifest diff is comparing against a moving target.

> **The project brief is not in this repo** (`docs/` was empty). The ESP32-C3 pin claims audited in
> §9 are the claims **as quoted in the task**, not as read from the brief file.

---

## Table: simulator concept → real ESPHome equivalent → verdict

### 1. `restore_mode`

| Simulator concept | Real ESPHome equivalent | Verdict |
| --- | --- | --- |
| `RestoreMode.ALWAYS_OFF` (`base.py:84`) | `ALWAYS_OFF` — and it is already ESPHome's **default** | **exact match** |
| `RestoreMode.RESTORE_LAST` (`base.py:86`) | `RESTORE_DEFAULT_OFF` (restore from flash, fall back to OFF) | **renamed** |
| `RestoreMode.SENSE_ACTUAL` (`base.py:82`) | nothing. `DISABLED` is the nearest keyword and does **not** sense anything | **not expressible** without extra hardware — see §Wiring |
| — | `RESTORE_DEFAULT_ON` | not modelled (fine) |
| — | `RESTORE_INVERTED_DEFAULT_OFF`, `RESTORE_INVERTED_DEFAULT_ON` | not modelled (fine) |
| — | `ALWAYS_ON` | not modelled (fine) |
| — | `DISABLED` | not modelled |

Note: there is **no bare `RESTORE_INVERTED`** and **no `RESTORE_LAST`** in ESPHome. The inverted
modes always carry a `_DEFAULT_OFF` / `_DEFAULT_ON` suffix.

### 2. Entity naming

| Simulator concept | Real ESPHome equivalent | Verdict |
| --- | --- | --- |
| `Entity.object_id` as the primary identity | `object_id` is **derived from `name:`**, never set directly | **renamed / not settable** |
| object_id `veyviz_version` ← name `"Veyviz Version"` | `veyviz_version` | **exact match** |
| object_id `device_type` ← name `"Device Type"` | `device_type` | **exact match** |
| object_id `uptime` ← `"Uptime"` | `uptime` | **exact match** |
| object_id `wifi_signal` ← `"WiFi Signal"` | `wifi_signal` | **exact match** |
| object_id `status` ← `"Status"` | `status` | **exact match** |
| object_id `restart` ← `"Restart"` | `restart` | **exact match** |
| object_id `factory_reset` ← `"Factory Reset"` | `factory_reset` | **exact match** |
| object_id `wall1` ← name `"Wall Switch 1"` (`base.py:472-477`) | real object_id is `wall_switch_1` | **MISMATCH — manifest diff will fail** |
| object_id `hold{n}` ← name `"<Channel> Manual Hold"` (`base.py:454-460`) | real object_id is `<channel>_manual_hold` | **MISMATCH — manifest diff will fail** |
| object_id `relay1`, `meter_voltage` (planned) | achievable only via `name: "Relay1"` / `name: "Meter Voltage"` | `meter_voltage` OK; `relay1` forces an ugly name |
| `id:` in YAML | C++ variable name for code generation only; never crosses the API | **does not exist** on the wire |
| `entity_key()` SHA-1 over `"{kind}.{object_id}"` (`esphome_api.py:105-113`) | FNV-1 over the name with snake_case+sanitize applied (`release`); raw-name FNV-1 (`dev`) | **renamed** — harmless, `entity_manifest()` strips `key` |

### 3. `status` binary sensor and `status_led`

| Simulator concept | Real ESPHome equivalent | Verdict |
| --- | --- | --- |
| `status` binary_sensor, `device_class=connectivity`, `entity_category=diagnostic` (`base.py:414-420`) | `binary_sensor: platform: status` — same device_class and entity_category, applied automatically | **exact match** on the manifest |
| — | `is_status_binary_sensor` bool in `ListEntitiesBinarySensorResponse` field 6 | **missing from simulator descriptor** |
| `status` published `True` at boot, never changes (`base.py:507`) | value = `network::is_connected() && api_server->is_connected()`, polled every `1s` | **semantic divergence** (see notes) |
| `VirtualDevice.status_led` string attribute, **no entity** (`base.py:361-363`) | `status_led:` is a top-level component with only `pin` and `id` — it creates **no entity** | **exact match** on that point |
| `status_led = "ok"` meaning *solid on* | real component is **OFF** when healthy; slow blink = warning; fast blink = error | **MISMATCH in semantics** |
| — | "no API client connected" counts as a **warning** → the LED slow-blinks whenever the hub is down | not modelled |

### 4. `uptime` and `wifi_signal`

| Simulator field | Real ESPHome (`sensor: platform: uptime`, default `type: seconds`) | Verdict |
| --- | --- | --- |
| `unit_of_measurement="s"` | `UNIT_SECOND` = `"s"` | **exact match** |
| `device_class="duration"` | `DEVICE_CLASS_DURATION` = `"duration"` | **exact match** |
| `accuracy_decimals=0` | `0` | **exact match** |
| `entity_category="diagnostic"` | `ENTITY_CATEGORY_DIAGNOSTIC` — **applied by default** | **exact match** |
| *(absent)* | `icon = ICON_TIMER = "mdi:timer-outline"` — applied by default | **MISSING from simulator** |
| *(no such field)* | `state_class = STATE_CLASS_TOTAL_INCREASING` | **MISSING — `Entity` has no `state_class` field at all** |
| publishes every `tick_period` (1 s) | default `update_interval: 60s` | divergence in cadence |

| Simulator field | Real ESPHome (`sensor: platform: wifi_signal`) | Verdict |
| --- | --- | --- |
| `unit_of_measurement="dBm"` | `UNIT_DECIBEL_MILLIWATT` = `"dBm"` | **exact match** |
| `device_class="signal_strength"` | `DEVICE_CLASS_SIGNAL_STRENGTH` | **exact match** |
| `accuracy_decimals=0` | `0` | **exact match** |
| `entity_category="diagnostic"` | applied by default | **exact match** |
| *(no such field)* | `state_class = STATE_CLASS_MEASUREMENT` | **MISSING** |
| publishes `UNAVAILABLE` on wifi down (`base.py:599`) | if wifi is down there is no API connection to publish over; the hub sees the whole device drop | **semantic divergence** (harmless, unobservable) |

Both are `entity_category: diagnostic` **by default** — the answer to the direct question is **yes**,
the firmware YAML does not need to set it.

### 5. Native API surface

| Simulator concept | Real ESPHome / aioesphomeapi | Verdict |
| --- | --- | --- |
| `ConnectionState` = DISCONNECTED / CONNECTING / HANDSHAKE / CONNECTED | `ReconnectLogicState` = RESOLVING / CONNECTING / HANDSHAKING / READY / DISCONNECTED; `ConnectionState` = INITIALIZED / HOST_RESOLVED / SOCKET_OPENED / HANDSHAKE_COMPLETE / CONNECTED / CLOSED | **incomplete** — no host-resolution phase |
| `encryption_key="sim-noise-key"` compared for equality (`esphome_api.py:391`) | `Noise_NNpsk0_25519_ChaChaPoly_SHA256`, prologue `b"NoiseAPIInit\x00\x00"`, PSK = base64 of exactly **32 bytes** | **plausible but wrong shape** |
| — | handshake also carries the server name + MAC; client can reject on mismatch (`BadNameAPIError`, `BadMACAddressAPIError`) | not modelled |
| `AuthenticationError` | password auth was **removed in ESPHome 2026.1.0**; only noise remains | keep the class, drop any password semantics |
| `reconnect_backoff=(1, 2, 4, 8, 15)` (`esphome_api.py:436`) | `wait = round(min(1.8 ** min(tries, 10), 60.0))` → **2, 3, 6, 10, 19, 34, 60, 60 …** s | **wrong numbers** |
| — | unexpected disconnect retries with `wait = 0` (immediate); *expected* disconnect waits `EXPECTED_DISCONNECT_COOLDOWN = 5.0` s | not modelled |
| — | on auth/encryption error `_tries = MAXIMUM_BACKOFF_TRIES = 100` → straight to the 60 s cap | not modelled |
| — | `KEEP_ALIVE_FREQUENCY = 20.0` s ping, pong timeout = `20 × 4.5 = 90` s | **absent** |
| `APIClient.list_entities()` returns a list synchronously | `ListEntitiesRequest` → a **stream** of per-domain responses terminated by `ListEntitiesDoneResponse` | **renamed / restructured** |
| `send_command(object_id, …)` (`esphome_api.py:374`) | all `*CommandRequest` messages address by `fixed32 key`, never by object_id | **not expressible** as written |
| `switch_command(..., toggle=True)` (`base.py:657`) | `SwitchCommandRequest` has only `key`, `state`, `device_id` — **no toggle field** | **does not exist** |
| `execute_service(name, **kwargs) -> Any` | `ExecuteServiceRequest{key, args[], call_id, return_response}`; return value only via `api.respond` + `supports_response`, and only as JSON bytes | **renamed + over-permissive** |
| `UNAVAILABLE` on a switch entity (`base.py:545-546`) | `SwitchStateResponse` has **no `missing_state` field** (binary_sensor/sensor/text_sensor/number/select do) | **not expressible** |
| *(absent)* | `HelloRequest` / `HelloResponse` (protocol version negotiation) | missing |
| *(absent)* | `DeviceInfoRequest` / `DeviceInfoResponse` | missing as a *message*; `DeviceInfo` dataclass exists but omits `compilation_time`, `manufacturer`, `has_deep_sleep`, `suggested_area`, `devices[]`, `areas[]`, `api_encryption_provisionable` |
| *(absent)* | `PingRequest` / `PingResponse` | missing |
| *(absent)* | `DisconnectRequest` / `DisconnectResponse` + `DisconnectReason` enum | missing — sim disconnects are unilateral |
| *(absent)* | `SubscribeLogsRequest` / `SubscribeLogsResponse` + `LogLevel` enum | missing — the hub will want this |
| *(absent)* | `GetTimeRequest` / `GetTimeResponse` (`time: platform: homeassistant`) | missing — needed for the 2 h hold timer and schedules |
| *(absent)* | `SubscribeHomeAssistantStatesRequest` / `HomeAssistantStateResponse` | missing |
| *(absent)* | `SubscribeHomeassistantServicesRequest` / `HomeassistantActionRequest` (device → hub) | missing |
| *(absent)* | `NoiseEncryptionSetKeyRequest` / `Response` (runtime key provisioning) | missing |
| device behaviour independent of client count (`esphome_api.py:277-280`) | **`api: reboot_timeout` defaults to `15min`** — a real node reboots itself if no client connects | **the simulator's central promise is false on default firmware** |
| state pushed immediately (`esphome_api.py:412`) | `api: batch_delay` defaults to `100ms` — updates are coalesced | divergence |
| unbounded `self._clients` list | `max_connections` default **5** on ESP32; `max_send_queue` default **8**, exceeded ⇒ client dropped | not modelled |

### 6. BL0940

| Simulator concept | Real ESPHome (`sensor: platform: bl0940`) | Verdict |
| --- | --- | --- |
| a `BL0940` model exists | **yes**, the component is real: `sensor:`, `number:` (calibration) and `button:` (reset calibration) platforms | **exists** |
| voltage | `voltage:` — `V`, 1 dp, `device_class: voltage`, `state_class: measurement` | **exact match** (given the right YAML) |
| current | `current:` — `A`, 2 dp, `current`, `measurement` | **exact match** |
| power | `power:` — `W`, 0 dp, `power`, `measurement` | **exact match** |
| energy | `energy:` — `kWh`, 0 dp, `energy`, `total_increasing` | **exact match** |
| internal temperature | `internal_temperature:` — `°C`, 0 dp, `temperature`, `measurement` | **exact match** |
| external temperature | `external_temperature:` — same, "often not connected and gives garbage data" | **exact match** |
| power factor | — | **does not exist** on BL0940 |
| frequency | — | **does not exist** (mains frequency is a fixed `AC_FREQ_SEL` register bit, not a sensor) |
| apparent / reactive power | — | **does not exist** |
| anti-creep as a device behaviour | **no config option.** The chip's fast-RMS threshold is hard-coded in the component's init table (`I_FAST_RMS_CTRL = 0x181C`) and is not exposed | **must be a `filters:` entry** |

### 7. LD2410 / LD2450

These are YAML **sub-keys**, not object_ids — the object_id still comes from whatever `name:` you
give each one. "Exists" below means "there is a real sensor carrying this quantity".

| Planned simulator sensor | LD2410 | LD2450 | Verdict |
| --- | --- | --- | --- |
| `mmwave_presence` | `binary_sensor: has_target` | `binary_sensor: has_target` | **renamed** |
| `mmwave_moving` | `binary_sensor: has_moving_target` | `binary_sensor: has_moving_target` | **renamed** |
| `mmwave_still` | `binary_sensor: has_still_target` | `binary_sensor: has_still_target` | **renamed** |
| `mmwave_distance` | **three** sensors: `moving_distance`, `still_distance`, `detection_distance` (all `cm`, `device_class: distance`) | only per-target `target_N.distance` (N = 1..3); **no aggregate distance** | **renamed on LD2410; does not exist as a single value on LD2450** |
| `mmwave_moving_energy` | `moving_energy` (`%`, 0–100, `icon: mdi:motion-sensor`) | — | **renamed on LD2410; does not exist on LD2450** |
| `mmwave_still_energy` | `still_energy` (`%`, 0–100, `icon: mdi:flash`) | — | **renamed on LD2410; does not exist on LD2450** |
| `mmwave_target_count` | — | `target_count`, plus `still_target_count`, `moving_target_count`, and `zone_N.{target_count, still_target_count, moving_target_count}` | **does not exist on LD2410; renamed on LD2450** |
| — | `light` (illuminance, engineering mode only), `out_pin_presence_status`, `g0`–`g8` per-gate `{move_energy, still_energy}` | `target_N.{x, y, speed, angle, distance, resolution}` | extra entities to account for |
| — | `switch:` `engineering_mode`, `bluetooth`; `select:` `distance_resolution`, `baud_rate`, `light_function`, `out_pin_level`; `number:` `timeout` + per-gate thresholds; `text_sensor:` `version`, `mac_address`; `button:` | `switch:` `bluetooth`, `multi_target`; `number:` `presence_timeout`, `zone_N`; `button:` `factory_reset`, `restart`; `text_sensor:` `version`, `mac_address`, `target_N`; `select:` `baud_rate`, `zone_type` | extra entities |
| instantaneous presence transitions | **default filter `settle: 1000ms` on every binary sensor**, and `throttle_with_priority: 1000ms` on every sensor | same `settle: 1000ms` default on binary sensors | **simulator is optimistic by ~1 s** |

### 8. User-defined services / actions

| Simulator concept | Real ESPHome | Verdict |
| --- | --- | --- |
| `api: services:` (docstring, `esphome_api.py:355`) | key was renamed to **`actions:`** with `- action: <name>`; `services:` / `- service:` still accepted | **renamed** |
| service name = bare name | Home Assistant sees `esphome.<node_name>_<action_name>` | **renamed** |
| `**kwargs`, any Python type | declared up front in `ListEntitiesServicesResponse` as typed `args[]`. Types: `bool`, `int`, `float`, `string`, `bool[]`, `int[]`, `float[]`, `string[]` | **constrained** |
| — | no dicts/objects, no optional args, no defaults | **not expressible** |
| `execute_service(...) -> Any` returns a Python object | `supports_response`: `none` (default) / `status` / `optional` / `only`, via the `api.respond` action; payload is **JSON bytes** in `ExecuteServiceResponse` | **renamed + over-permissive** |
| addressed by name | `ExecuteServiceRequest` addresses by `fixed32 key` | **renamed** |

### 9. ESP32-C3 pin map (brief claims as quoted in the task)

| Brief claim | Reality | Verdict |
| --- | --- | --- |
| GPIO 9 is BOOT | **correct.** GPIO9 held low at reset ⇒ ROM serial bootloader; internal pull-up so unconnected = normal boot | **exact match** |
| GPIO 2 is a strapping pin | **correct.** ESP-IDF and ESPHome both list `{2, 8, 9}` as the C3's strapping pins | **exact match** |
| GPIO 8 is a strapping pin | **correct** | **exact match** |
| GPIO 8 "needs a 10k pull-up" | **overstated and the 10k is misattributed.** Espressif's rule is: GPIO8 must be driven **HIGH** to enter the serial bootloader *reliably*, and `GPIO8=0 & GPIO9=0` is an invalid combination with undefined behaviour. **In normal boot (GPIO9 high) GPIO8 is ignored.** The "10 kΩ" in Espressif's text is a 10 kΩ **pull-DOWN on GPIO9** for a BOOT button, because GPIO9 has a ~45 kΩ internal pull-up. ESPHome separately warns that "attaching external pullup/down resistors to strapping pins can cause unexpected failures." | **brief is wrong** |
| GPIO 11–17 are internal flash | **off by one at the bottom, in a way that matters.** GPIO**12–17** are SPIHD/SPIWP/SPICS0/SPICLK/SPID/SPIQ and **ESPHome rejects them outright**. GPIO**11**'s IO-MUX pad is **VDD_SPI** (the flash *power* pin, not a data line) — ESP-IDF's GPIO table lists it with no restriction and **ESPHome will silently accept `pin: GPIO11`** | **brief right in spirit, wrong in a way that defeats the compiler's safety net** |
| GPIO 18/19 are native USB | **correct.** USB-Serial-JTAG. ESPHome only *warns*; it does not reject | **exact match** |
| *(not in the brief)* | GPIO20 = U0RXD, GPIO21 = U0TXD — the default UART0 console | **missing from the brief** |
| *(not in the brief)* | GPIO0–GPIO5 are the ADC pins and the **only** deep-sleep wake pins | **missing from the brief** |
| *(not in the brief)* | the C3 has 22 GPIOs total, GPIO0–GPIO21 | context |

**UNVERIFIED:** whether GPIO11 is bonded out on the specific **ESP32-C3-MINI-1** module
(`VirtualDevice.model`, `base.py:325`). The Espressif module datasheet is a PDF on
`espressif.com`, which this sandbox cannot reach. Modules with in-package flash normally do not
expose it. **Treat GPIO11 as unusable until somebody reads the module datasheet.**

---

## Findings in detail

### 1. `restore_mode` — real firmware cannot sense a latching relay

The complete, real set (`esphome/components/switch/__init__.py`, `RESTORE_MODES`, identical on
`release` 2026.7.4 and `dev`):

```
RESTORE_DEFAULT_OFF
RESTORE_DEFAULT_ON
RESTORE_INVERTED_DEFAULT_OFF
RESTORE_INVERTED_DEFAULT_ON
ALWAYS_OFF            (default)
ALWAYS_ON
DISABLED
```

`DISABLED` is documented as "leaves it up to the downstream platform component to decide. For
example, the component **could** read hardware and determine the state". That wording invites the
`SENSE_ACTUAL` reading. **It is not what happens.** Tracing it:

- `Switch::get_initial_state_with_restore_mode()` (`esphome/components/switch/switch.cpp`) returns
  an **empty optional** when the `DISABLED` mask is set.
- `GPIOSwitch::setup()` (`esphome/components/gpio/switch/gpio_switch.cpp`) does
  `bool initial_state = this->get_initial_state_with_restore_mode().value_or(false);` and then
  unconditionally calls `turn_off()` — twice, once before and once after `pin_->setup()`.

So `restore_mode: DISABLED` on a `gpio` switch means **"come up OFF and don't touch flash"**, not
"read the contact". A GPIO switch owns an *output* pin; there is nothing to read back, and with a
latching relay driven by a coil pulse the pin level carries no information about contact position
at all.

`RESTORE_*` modes persist through `ESPPreferenceObject`: `Switch::publish_state()` calls
`this->rtc_.save(&this->state)` on **every** state change when the persistent mask is set — i.e.
an NVS write on every wall-switch flip. `RelayChannel.set()` (`base.py:167-184`) writes
`remembered_state` unconditionally regardless of mode; real firmware only writes for `RESTORE_*`.
The observable behaviour is the same, but the flash-wear model is not.

**Conclusion: the simulator is modelling a capability the hardware does not have.** See §Wiring.

Docs: <https://esphome.io/components/switch/> ·
<https://esphome.io/components/switch/gpio/> ·
source `esphome/components/switch/__init__.py`, `esphome/components/switch/switch.cpp`,
`esphome/components/gpio/switch/gpio_switch.cpp`

### 2. Entity naming — `name:` drives everything

`EntityBase::write_object_id_to()` in `esphome/core/entity_base.cpp` (identical on `release` and
`dev`):

```cpp
for (size_t i = 0; i < len; i++)
  buf[i] = to_sanitized_char(to_snake_case_char(this->name_[i]));
```

and in `esphome/core/helpers.h`:

```cpp
constexpr char to_snake_case_char(char c) {
  return (c == ' ') ? '_' : (c >= 'A' && c <= 'Z') ? c + ('a' - 'A') : c;
}
constexpr char to_sanitized_char(char c) {
  return (c == '-' || c == '_' || (c >= '0' && c <= '9') ||
          (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z')) ? c : '_';
}
```

The rules, exactly:

1. space → `_`
2. `A`–`Z` → lowercase
3. anything not in `[A-Za-z0-9_-]` → `_`
4. **no** collapsing of runs, **no** trimming, applied strictly per character
5. max length 120 (`(max_data_length) = 120` on the `object_id` field in `api.proto`, matching
   `config_validation.NAME_MAX_LENGTH`)

Traps that follow:

- `name: "Relay #1"` → object_id `relay__1` (two underscores: one for the space, one for `#`).
- `name: "Geyser (Bath 1)"` → `geyser__bath_1_`.
- Two entities whose names sanitize to the same string are a real collision. Keep names distinct
  after sanitisation, not just distinct.

**There is no `object_id:` YAML key.** Grepping `esphome/const.py` finds only
`CONF_DISCOVERY_OBJECT_ID_GENERATOR`, which is an MQTT-discovery concern and does not touch the
native API. `id:` is a C++ variable name used by lambdas and actions; it is never transmitted.

If `name:` is empty or `None`, `EntityBase::configure_entity_()` falls back to the device's
`friendly_name` (or the node `name`), sanitised the same way.

Finally: Home Assistant's `entity_id` is **not** the object_id — HA composes it from the device
name and the entity name. The Phase 2 diff must compare `object_id`, never an HA entity_id.

Docs: <https://esphome.io/components/esphome/> ·
source `esphome/core/entity_base.cpp`, `esphome/core/helpers.h`,
`esphome/components/api/api.proto`

### 3. `status` and `status_led`

`binary_sensor: platform: status` creates **exactly one** binary_sensor. Its schema
(`esphome/components/status/binary_sensor.py`) applies `DEVICE_CLASS_CONNECTIVITY` and
`ENTITY_CATEGORY_DIAGNOSTIC` automatically, with `update_interval` defaulting to `1s`. It also sets
`is_status_binary_sensor = true` (field 6 of `ListEntitiesBinarySensorResponse`) — a flag the
simulator's `descriptor()` does not carry.

Its value (`status_binary_sensor.cpp`) is
`network::is_connected() && api_server->is_connected()`. Since it can only be *read* over the API
when a client is connected, over the native API it is effectively always ON when observed; its real
purpose is the MQTT last-will / HA availability path. The simulator publishing a constant `True`
is therefore close enough — but note the simulator's value is meaningful with zero clients, which
real firmware never shows anyone.

`status_led:` **creates no entity.** Its only configuration variables are `pin` and `id`; there is
no `name`, no `entity_category`, no domain. `VirtualDevice.status_led` being a plain attribute is
**correct**. What is wrong is the state vocabulary. Real behaviour, verbatim from the docs:

- blink slowly (~1 s) when a **warning** is active — "the WiFi/MQTT connections are disrupted, or
  **if the native API component is included but no client is connected**"
- blink quickly when an **error** is active
- **"Stay off otherwise."**

So there is no "solid on = healthy" state. `base.py:498/511/612` setting `status_led = "ok"`
(documented as *solid*) should be `"off"`, and `"warning"` should also be raised whenever
`api.client_count == 0`, not only when wifi is down. This matters operationally: on a real
installation the LED slow-blinks the entire time the hub is unreachable, and an installer will read
that as a fault.

(If the product needs a single shared LED, the alternative is
`light: platform: status_led`, which *does* create a light entity.)

Docs: <https://esphome.io/components/binary_sensor/status/> ·
<https://esphome.io/components/status_led/> ·
source `esphome/components/status/binary_sensor.py`,
`esphome/components/status/status_binary_sensor.cpp`

### 4. `uptime` / `wifi_signal`

Both real platforms exist under exactly those names, both are `entity_category: diagnostic` by
default, both default to `update_interval: 60s`. Full defaults from
`esphome/components/uptime/sensor/__init__.py` and
`esphome/components/wifi_signal/sensor.py`:

| | `uptime` (type `seconds`) | `wifi_signal` |
| --- | --- | --- |
| unit | `s` | `dBm` |
| accuracy_decimals | 0 | 0 |
| device_class | `duration` | `signal_strength` |
| **state_class** | **`total_increasing`** | **`measurement`** |
| icon | **`mdi:timer-outline`** | *(none)* |
| entity_category | `diagnostic` | `diagnostic` |

The two bolded rows are the gaps. `state_class` is the more serious of the two: the `Entity`
dataclass in `esphome_api.py:116-148` has **no `state_class` field**, yet
`ListEntitiesSensorResponse` carries it as field 10 and it is what makes the BL0940 `energy` total
usable in Home Assistant's energy dashboard. Every sensor in the manifest will diff as different
until this is added.

`uptime` also has a `type: timestamp` variant (requires a `time:` component) with `device_class:
timestamp` and no unit.

Docs: <https://esphome.io/components/sensor/uptime/> ·
<https://esphome.io/components/sensor/wifi_signal/>

### 5. Native API

**Noise handshake.** From `aioesphomeapi/_frame_helper/noise.py`:

```python
proto = NoiseConnection.from_name(b"Noise_NNpsk0_25519_ChaChaPoly_SHA256", ...)
proto.set_as_initiator()
proto.set_psks(self._decode_noise_psk())
proto.set_prologue(b"NoiseAPIInit\x00\x00")
```

Client hello frame is `b"\x01\x00\x00"`. The PSK must decode from base64 to **exactly 32 bytes**
or the client raises `InvalidEncryptionKeyAPIError` before any network traffic. The server's hello
carries its name and MAC, and the client will abort with `BadNameAPIError` /
`BadMACAddressAPIError` if either differs from what was expected — an identity check the simulator
does not model. The simulator's `"sim-noise-key"` is not a valid PSK shape; the same string in a
real YAML would fail validation.

The simulator's handshake **is structurally plausible** (`CONNECTING → HANDSHAKE → CONNECTED`,
wrong key ⇒ `AuthenticationError`) but omits host resolution, which in practice is where mDNS
flakiness lives.

**Reconnect backoff.** `aioesphomeapi/reconnect_logic.py`:

```python
MAXIMUM_BACKOFF_TRIES = 100
MAXIMUM_BACKOFF = 60.0
DEEP_SLEEP_MAXIMUM_BACKOFF = 15.0
EXPECTED_DISCONNECT_COOLDOWN = 5.0
...
tries = min(self._tries, 10)
wait_time = round(min(1.8 ** tries, max_backoff))
```

Real sequence: **2, 3, 6, 10, 19, 34, 60, 60, 60 …** seconds. The first retry after an *unexpected*
disconnect is scheduled with `wait = 0` (immediate); an *expected* disconnect waits 5 s. On an
encryption/auth failure `_tries` is jammed to 100, so it retries at the 60 s cap forever. The
simulator's `(1, 2, 4, 8, 15)` is invented.

**Keepalive.** `KEEP_ALIVE_FREQUENCY = 20.0` s (`aioesphomeapi/core.py:69`), pong timeout =
`20 × KEEP_ALIVE_TIMEOUT_RATIO (4.5) = 90` s. Other timeouts: `TCP_CONNECT_TIMEOUT = 60.0`,
`HANDSHAKE_TIMEOUT = 60.0`, `CONNECT_REQUEST_TIMEOUT = 30.0`, `DISCONNECT_RESPONSE_TIMEOUT = 10.0`.
The simulator has no ping at all, so it can never reproduce the 90 s stale-connection detection
window — which is exactly the window in which a hub thinks a dead node is still alive.

**`api: reboot_timeout` — read this one twice.** Default `15min`. The device **reboots itself if no
API client connects for 15 minutes.** The simulator's docstring
(`esphome_api.py:277-280`) states as a design invariant that "a device's behaviour must not depend
on whether anyone is connected" and that pulling every client off "has to leave the relay logic
untouched". On default ESPHome firmware that is false: the node reboots every 15 minutes while the
hub is down, and every reboot re-runs `restore_mode`. Any scenario asserting hours of correct
local behaviour with the hub dead is testing something the firmware will not do unless
`reboot_timeout: 0s` is set explicitly.

**Missing messages the hub will actually need** (all from `esphome/components/api/api.proto`):
`HelloRequest`/`HelloResponse`, `DeviceInfoRequest`/`DeviceInfoResponse`,
`ListEntitiesDoneResponse`, `PingRequest`/`PingResponse`,
`DisconnectRequest`/`DisconnectResponse` (+ `DisconnectReason`),
`SubscribeLogsRequest`/`SubscribeLogsResponse` (+ `LogLevel`),
`GetTimeRequest`/`GetTimeResponse`,
`SubscribeHomeAssistantStatesRequest`/`HomeAssistantStateResponse`,
`SubscribeHomeassistantServicesRequest`/`HomeassistantActionRequest`,
`NoiseEncryptionSetKeyRequest`/`Response`, `ExecuteServiceResponse`.

**`UNAVAILABLE` is not universal.** `missing_state` exists on `BinarySensorStateResponse`,
`SensorStateResponse`, `TextSensorStateResponse`, `NumberStateResponse`, `SelectStateResponse` and
others — but **not on `SwitchStateResponse`**, which carries only `key`, `state`, `device_id`.
`VirtualDevice.power_loss()` (`base.py:545-546`) sets *every* entity to `UNAVAILABLE` including
switches. On real hardware the connection simply drops and the client marks the whole device
unavailable. The docstring at `esphome_api.py:16-17` ("Real ESPHome signals this with a NaN state
and the `missing_state` flag") is therefore right for sensors and wrong for switches.

Docs: <https://esphome.io/components/api/> ·
source `esphome/components/api/api.proto`, `aioesphomeapi/reconnect_logic.py`,
`aioesphomeapi/connection.py`, `aioesphomeapi/core.py`,
`aioesphomeapi/_frame_helper/noise.py`

### 6. BL0940

The component is real and current. UART constraints are enforced at compile time
(`FINAL_VALIDATE_SCHEMA` in `esphome/components/bl0940/sensor.py`): **4800 baud, 8 data bits,
parity NONE, both TX and RX required**. The datasheet's 1.5 stop bits is not representable in the
UART schema, and the component's own comment says so.

Six sensors only: `voltage`, `current`, `power`, `energy`, `internal_temperature`,
`external_temperature`. No power factor, no frequency, no apparent/reactive power.

**`legacy_mode` defaults to `true`.** That silently selects the original hard-coded calibration
constants (`33000 / 275000 / 1430 / (3.6e6 / 297)`) rather than anything derived from the actual
shunt and divider. Every rupee figure the platform produces depends on getting this right. Veyviz
must set `legacy_mode: false` and supply `reference_voltage` / `resistor_shunt` / `resistor_one` /
`resistor_two` matching its own board, or measure and set `voltage_reference` /
`current_reference` directly.

**Anti-creep is not a component feature.** There is no config key for it — the chip's fast-RMS
threshold is written from a fixed table in `bl0940.cpp`
(`I_FAST_RMS_CTRL = 0x181C`, "Fast RMS threshold 6172") and is not exposed. It must be a sensor
`filters:` entry, e.g.

```yaml
power:
  name: "Meter Power"
  filters:
    - lambda: return x < 2.0 ? 0.0 : x;
```

`clamp` (with `min_value` / `max_value` / `ignore_out_of_range`) also exists but only bounds a
value; it cannot zero a below-threshold reading. Filters run **before** publish, so the API never
sees the raw creep value — meaning the simulator must apply the same filter in the same place, or
the two will disagree on what the hub receives.

Docs: <https://esphome.io/components/sensor/bl0940/> ·
<https://esphome.io/components/sensor/> (filters) ·
source `esphome/components/bl0940/sensor.py`, `esphome/components/bl0940/bl0940.cpp`,
`esphome/components/sensor/__init__.py`

### 7. LD2410 / LD2450

Both components are real, both live under `sensor/` in the docs tree but expose multiple domains.

The critical structural point: **`mmwave_*` are not names ESPHome uses anywhere.** The YAML keys
above are configuration sub-keys, and the resulting object_id is derived from the `name:` you give
each sub-key. So the simulator *can* keep `mmwave_presence` as an object_id — but only by writing
`name: "Mmwave Presence"` in the firmware, which is a poor label in the app. Pick names that
sanitise to the object_ids you want, and pick them once.

Neither radar has a single "distance" reading:

- LD2410 gives `moving_distance`, `still_distance` and `detection_distance` (all cm,
  `device_class: distance`, `icon: mdi:signal`).
- LD2450 gives `target_N.distance` for N = 1..3 and no aggregate at all. If the presence node needs
  one number, it has to be computed (a `template` sensor, or `min` over the targets).

Energies are LD2410-only (`moving_energy`, `still_energy`, `%`, 0–100, plus per-gate `g0`–`g8`).
`target_count` is LD2450-only. Choosing one radar therefore decides which half of the planned
sensor set is even buildable — a `presence` device that wants both energies and target count needs
both modules.

**Default filters will change the timing tests.** Every LD2410/LD2450 binary sensor carries
`- settle: 1000ms` by default and every LD2410 sensor carries
`- throttle_with_priority: 1000ms`. Sub-second presence transitions do not reach the API unless
`filters: []` is set explicitly. The simulator's instantaneous publish is optimistic by about a
second.

LD2450 also needs a **hardware** UART: default 256000 baud, parity NONE, 1 stop bit.

Docs: <https://esphome.io/components/sensor/ld2410/> ·
<https://esphome.io/components/sensor/ld2450/> ·
source `esphome/components/ld2410/sensor.py`

### 8. User-defined actions

Real signature:

```yaml
api:
  actions:
    - action: start_effect
      variables:
        my_brightness: int
        my_effect: string
      then:
        - light.turn_on:
            id: my_light
            brightness: !lambda 'return my_brightness;'
```

Home Assistant sees `esphome.<node_name>_start_effect`. Types are exactly `bool`, `int`, `float`,
`string` and their array forms (`bool[]` → `std::vector<bool>`, etc.), matching the wire enum
`ServiceArgType {BOOL, INT, FLOAT, STRING, BOOL_ARRAY, INT_ARRAY, FLOAT_ARRAY, STRING_ARRAY}`.
There are no optional arguments, no defaults, and no structured/object type.

Returning data requires `api.respond` and `supports_response`
(`none` / `status` / `optional` / `only`), which produces an `ExecuteServiceResponse` carrying
`success`, `error_message` and JSON `response_data`. `APIServer.execute_service()` returning an
arbitrary Python object (`esphome_api.py:363-370`) has no equivalent unless the firmware opts into
that mechanism and serialises to JSON.

Note `api: custom_services:` is a *different* thing — a compile flag for external C++ components
using `CustomAPIDevice`, not the YAML actions.

Docs: <https://esphome.io/components/api/> · source `esphome/components/api/api.proto`

### 9. ESP32-C3

Primary sources:

- `espressif/esp-idf` → `docs/en/api-reference/peripherals/gpio/esp32c3.inc`:
  22 pins GPIO0–GPIO21; strapping pins **GPIO2, GPIO8, GPIO9**;
  "**GPIO12 ~ GPIO17** are usually used for SPI flash and are not recommended for other uses";
  "**GPIO18 and GPIO19** are used by USB-JTAG by default";
  GPIO0–GPIO5 are the ADC pins and the only deep-sleep wake sources.
- `espressif/esp-idf` → `components/soc/esp32c3/register/soc/io_mux_reg.h`:
  `IO_MUX_GPIO11_REG = PERIPHS_IO_MUX_VDD_SPI_U`, `GPIO12..17 = SPIHD/SPIWP/SPICS0/SPICLK/SPID/SPIQ`,
  `GPIO20 = U0RXD`, `GPIO21 = U0TXD`.
- `espressif/esptool` → `docs/en/advanced-topics/boot-mode-selection.rst`:
  boot strap = **GPIO9** (low ⇒ ROM bootloader, internal pull-up ⇒ normal boot);
  second strap = **GPIO8**, which "must also be driven **High**, in order to enter the serial
  bootloader reliably. The strapping combination of GPIO8 = 0 and GPIO9 = 0 is invalid and will
  trigger unexpected behavior. **In normal boot mode (GPIO9 high), GPIO8 is ignored.**";
  and the 10 kΩ figure: "The ESP32-C3 has a 45k ohm internal pull-up/pull-down resistor at
  **GPIO9** … If you want to connect a switch button to enter the boot mode, this has to be a
  strong pull-down. For example a **10k resistor to GND**."
- `esphome/esphome` → `esphome/components/esp32/gpio_esp32_c3.py` (identical on `release` and
  `dev`): rejects pins outside 0–21; **rejects GPIO12–17** with "already used by the SPI/PSRAM
  interface"; **warns** on GPIO18/19; **warns** on GPIO2/8/9 via `check_strapping_pin`.
- `esphome/esphome` → `esphome/pins.py`: the strapping warning text is
  "Attaching external pullup/down resistors to strapping pins can cause unexpected failures."

**Pin budget, and why it decides the latching question.** Starting from 22 pins:

| Pins | Status |
| --- | --- |
| 12, 13, 14, 15, 16, 17 | flash bus — ESPHome refuses them |
| 11 | VDD_SPI — ESPHome *allows* it, hardware does not (see UNVERIFIED note above) |
| 18, 19 | USB-Serial-JTAG; usable, but using them forfeits USB flashing/console recovery in the field |
| 20, 21 | UART0 console; usable only if the logger moves to USB-CDC or `baud_rate: 0` |
| 2, 8, 9 | strapping; usable "with care", and the ESPHome guidance is *not* to hang external pulls on them |
| 0, 1, 3, 4, 5, 6, 7, 10 | **8 pins with no encumbrance at all** |

A 4-channel switch module needs 4 relay drives + 4 wall-switch inputs = 8, which consumes the
unencumbered set exactly, before the status LED. Adding the 4 relay feedback inputs that
`SENSE_ACTUAL` requires (§Wiring) needs 4 more, forcing relay or switch lines onto GPIO2/8/9 and/or
GPIO20/21. It fits on paper and leaves nothing. **This is a hardware-selection question, not a
firmware one** — flagging it because it is the constraint that decides whether latching feedback is
achievable on this MCU at all. The Veyviz schematic was not available in this repo, so this is a
count against the verified pin map, not a review of the actual board.

Docs: <https://esphome.io/components/esp32/> ·
<https://esphome.io/guides/faq/#why-am-i-getting-a-warning-about-strapping-pins>

---

## Changes required before Phase 2

Ordered by whether they block the manifest diff, break a safety claim, or break a behavioural test.

### A. Blocks the manifest diff — must fix or the test cannot pass

1. **Derive `object_id` from `name` in the simulator.** Add the exact transform
   (`space → _`, `A-Z → lowercase`, everything outside `[A-Za-z0-9_-] → _`, per character, no
   collapsing, cap 120) as a helper, and have `APIServer.add()` compute `object_id` from `name`
   rather than accept it as an argument. Keep an explicit override only for tests. Anything else
   guarantees drift.
2. **Fix the two known naming mismatches** in `sim/devices/base.py`:
   - `add_wall_switch` (`base.py:469-481`): object_id `wall{index}` vs name `"Wall Switch {index}"`
     → real object_id `wall_switch_{index}`. Pick one and make both sides agree.
   - `add_channel`'s hold entity (`base.py:453-465`): object_id `hold{index}` vs name
     `"{channel} Manual Hold"` → real object_id `{channel}_manual_hold`.
3. **Add `state_class` to `Entity`** and to `Entity.descriptor()`. Every ESPHome sensor carries it
   (`ListEntitiesSensorResponse` field 10) and it is load-bearing for the energy dashboard. Set
   `total_increasing` on `uptime` and BL0940 `energy`; `measurement` on `wifi_signal` and the rest
   of the BL0940 sensors.
4. **Add the platform-default fields the simulator currently omits:**
   - `uptime`: `icon="mdi:timer-outline"`
   - `restart` button: `device_class="restart"`, `icon="mdi:restart"`
   - `factory_reset` button: `device_class="restart"`, `icon="mdi:restart-alert"`
   All four are applied automatically by the real platforms
   (`esphome/components/restart/button/__init__.py`,
   `esphome/components/factory_reset/button/__init__.py`), so the compiled entity list will have
   them whether the YAML mentions them or not.
5. **Add `is_status_binary_sensor: true`** to the `status` entity descriptor, or decide the diff
   ignores that field and document the decision.
6. **Decide about `force_update` and `device_id`.** `ListEntitiesSensorResponse` carries
   `force_update` (field 8) and every `ListEntities*` carries `device_id` (sub-devices). Either
   model them or make the diff explicitly ignore them — an implicit omission will surface as noise.
7. **Model `internal:`.** An entity marked `internal: true` (or given only an `id:` with no
   `name:`) is **never sent over the API**. The extractor and the simulator must both exclude
   those, or every internal helper entity in the firmware shows up as a spurious diff.
8. **Pin the ESPHome version.** Update `ESPHOME_VERSION` from `2025.5.0` to whatever Phase 2
   actually compiles, and make the Makefile/CI pin the same version. The object_id rules are stable
   across 2025.5 → 2026.7, but the entity-key derivation and the removal of password auth are not.

### B. Breaks a safety or architectural claim

9. **Replace `RestoreMode` with the real enum.** Map:
   `ALWAYS_OFF → ALWAYS_OFF`, `RESTORE_LAST → RESTORE_DEFAULT_OFF`, and **delete `SENSE_ACTUAL`**
   as a `restore_mode` value. Sensing is a *platform* choice (template switch + feedback GPIO), not
   a restore mode, and conflating the two is what hides the missing hardware.
10. **Model the sensed-latching channel as what it actually is:** a `template` switch backed by a
    feedback `binary_sensor`, with `restore_mode: DISABLED`. Add the feedback input to
    `RelayChannel` so a channel that claims to sense has to declare which GPIO it senses on — that
    makes the missing aux contact a construction-time error, the same way
    `UnsafeChannelConfig` already makes a latching geyser a construction-time error.
11. **Set `api: reboot_timeout: 0s` in the firmware base package**, and add a simulator test that
    would fail if it were not set. Without it, the "device stands on its own with the hub down"
    invariant is contradicted by a self-reboot every 15 minutes. If Phase 2 decides it *wants* the
    watchdog reboot, then the simulator must model it — but it cannot silently be neither.
12. **Keep the heating-load guard, and add a YAML-side assertion.** ESPHome has no equivalent of
    `UnsafeChannelConfig`; `ALWAYS_OFF` is merely the default and any stray `restore_mode:` line
    silently overrides it. The Phase 2 test should assert that no channel driving a
    `HEATING_LOADS` member has a non-`ALWAYS_OFF` `restore_mode` in the compiled config.

### C. Breaks a behavioural test

13. **Fix the reconnect backoff** to `round(min(1.8 ** min(tries, 10), 60))` → 2, 3, 6, 10, 19, 34,
    60…, with `wait = 0` on the first retry after an unexpected drop, `5.0 s` after an expected
    one, and the jump straight to the 60 s cap on an auth failure.
14. **Add ping/keepalive:** 20 s interval, 90 s pong timeout. Without it the simulator cannot
    reproduce the window in which the hub believes a dead node is alive.
15. **Add a host-resolution state** to `ConnectionState` so mDNS failure is a distinct, testable
    failure mode rather than a generic connect error.
16. **Add `batch_delay` (100 ms default)** to state publishing, or explicitly document that the
    simulator models `batch_delay: 0ms` and set that in the firmware.
17. **Address commands by `key`, not `object_id`** in `APIServer.send_command()`, and delete the
    `toggle` command path (`base.py:657`) — `SwitchCommandRequest` has no such field. A hub-side
    toggle has to be read-then-write.
18. **Stop publishing `UNAVAILABLE` on switch entities.** Switches have no `missing_state` on the
    wire. In `power_loss()`, model the real thing: drop the connection and let the client mark the
    device unavailable wholesale.
19. **Fix the `status_led` vocabulary**: healthy is `"off"`, not `"ok"`, and `"warning"` must also
    be raised whenever `api.client_count == 0`.
20. **Model the LD2410/LD2450 default filters** (`settle: 1000ms` on binary sensors,
    `throttle_with_priority: 1000ms` on LD2410 sensors) or set `filters: []` in the firmware and
    accept the extra traffic. Presence-timing scenarios are currently ~1 s optimistic.
21. **Model the BL0940 anti-creep filter in the same place the firmware applies it** (before
    publish), so both sides agree on what the hub receives.
22. **Use a real noise PSK shape** (base64 of 32 bytes) in the device fixtures, so the same value
    is valid in both the simulator and the YAML.

### D. Firmware YAML decisions this audit forces

23. **`bl0940: legacy_mode: false`** plus real calibration constants for the Veyviz board.
    The default (`true`) picks legacy hard-coded references and will produce wrong energy figures.
24. **Rename the planned mmwave entities** to real ESPHome sub-keys, and choose `name:` values that
    sanitise to the intended object_ids. Decide LD2410 vs LD2450 first — `target_count` and the
    `*_energy` sensors do not coexist on one module.
25. **Use `api: actions:` (not `services:`)**, with argument types restricted to
    bool/int/float/string and their arrays, and adopt `api.respond` if any action must return data.
26. **Do not place relay drives, wall-switch inputs, or the status LED on GPIO2 / GPIO8 / GPIO9**
    if it can be avoided, and treat GPIO11 as unusable. ESPHome will not stop you on GPIO11.

### E. Test-harness note

`entity_manifest()` (`esphome_api.py:338-348`) is the right shape for the diff. What is missing is
the other side: a documented, reproducible way to get the entity list out of a compiled ESPHome
config. Whatever mechanism Phase 2 picks, it must produce `object_id`, `name`, domain,
`device_class`, `unit_of_measurement`, `accuracy_decimals`, `state_class`, `icon`,
`entity_category`, `disabled_by_default`, `assumed_state` — and must **exclude internal entities**.
**UNVERIFIED:** I did not confirm which ESPHome CLI command (if any) emits this directly; the
options that exist on paper are `esphome config` (validated YAML, needs post-processing to apply
platform defaults) or compiling for the `host` platform and reading the real `ListEntities` stream
with `aioesphomeapi`. The second is the only one guaranteed to include platform-applied defaults
such as `uptime`'s icon and state_class, and it is what I would recommend, but it should be
prototyped before Phase 2 commits to it.

---

## Wiring implications

### The latching relay needs a feedback contact. There is no firmware-only answer.

This is the finding that changes hardware.

`RelayChannel` (`base.py:109-215`) keeps `physical_state` — the contact position — separate from
`entity.state` — what the device reports — and reconciles them at boot "by sensing rather than
assuming". `on_power_loss()` correctly leaves a latching relay's contact where it was, and
`on_boot()` under `SENSE_ACTUAL` reports that position.

**Real firmware cannot do this with a `gpio` switch.** The GPIO drives the coil; with a bistable
relay the coil is pulsed and the pin level after boot carries no information about the contact.
There is no ESPHome mechanism, `restore_mode` or otherwise, that reads a latching relay's position:

- `ALWAYS_OFF` / `ALWAYS_ON` — force a position, ignoring reality.
- `RESTORE_DEFAULT_OFF` etc. — read the *firmware's memory* from NVS, which is exactly what the
  simulator's own docstring says is untrustworthy after an unpowered interval.
- `DISABLED` — sounds like sensing, is not: `get_initial_state_with_restore_mode()` returns empty
  and `GPIOSwitch::setup()` calls `.value_or(false)` and turns the pin off.

**Required hardware change.** Each latching channel needs a **feedback input**: either the second
pole of a DPDT/2-Form-C latching relay, or a dedicated auxiliary contact, wired back to a spare
GPIO through appropriate isolation. Then, in ESPHome:

```yaml
binary_sensor:
  - platform: gpio
    id: relay1_feedback
    pin:
      number: GPIOxx
      mode: {input: true, pullup: true}
    internal: true          # never crosses the API; keep it out of the manifest

switch:
  - platform: template
    name: "Relay 1"                 # → object_id relay_1
    lambda: 'return id(relay1_feedback).state;'
    optimistic: false
    assumed_state: false
    restore_mode: DISABLED          # do not let the switch layer force a position
    turn_on_action:  [ ... pulse the SET coil ... ]
    turn_off_action: [ ... pulse the RESET coil ... ]
```

That is stock ESPHome — no custom component. It is achievable. It is just not free:

- **+1 GPIO per latching channel.** On a 4-channel ESP32-C3-MINI-1 module that is 4 more inputs on
  top of 4 relay drives and 4 wall-switch inputs, against 8 unencumbered pins (see §9). Something
  has to give: a GPIO expander, a different MCU package, or fewer sensed channels.
- **+1 isolation path per channel**, since the aux contact sits on the mains side.
- **The coil driver changes.** A latching relay needs SET and RESET pulses. If both coils are
  driven independently that is 2 GPIOs per channel, not 1, unless an H-bridge or a
  latching-relay driver IC is used. The simulator's single-boolean `RelayChannel.set()` does not
  model a pulse at all — it models a level.

**If the feedback contact is not added**, then `SENSE_ACTUAL` must be deleted from the simulator
outright, because keeping it means every Phase 1 test that relies on correct post-outage state is
testing a machine that will not exist. The honest fallback for a latching channel with no feedback
is `RESTORE_DEFAULT_OFF` plus an explicit acknowledgement in the docs that the reported state after
a power cut is a *belief*, not a reading — and that belief is wrong precisely when the outage
outlasted whatever the firmware last wrote to NVS.

### Secondary wiring implications

- **The heating-load rule is already correct and should be enforced in copper, not code.**
  `HEATING_LOADS` on a latching relay is refused at construction. Good. But the reason it is a
  *wiring* defect is that no firmware can undo a held contact during an outage. Keep geyser / pump
  / motor / AC on fail-open coil relays at the board level, so that even a mis-flashed unit is safe.
- **Interlocks must be hardware.** ESPHome's `interlock:` option is explicitly documented as a
  *software* interlock, and the docs warn that "at reset time (before any of ESPHome's code runs)
  the relay GPIO pins may have pull-ups active, so the relay may be active before ESPHome can
  manually deactivate them", recommending SPDT-type relays for real interlocking. Anything with a
  motor and a direction (gate, curtain) needs a hardware interlock.
  <https://esphome.io/components/switch/gpio/>
- **The pin the relay sits on matters at reset.** For the ~200 ms between reset release and
  `GPIOSwitch::setup()` running, the pin is in its ROM default state. Relay drive lines should be
  chosen so that the ROM default drives the relay **off**, and should not be on GPIO2/8/9 where a
  board-level pull could also break boot. ESPHome's own guidance is to avoid external pull
  resistors on strapping pins entirely.
- **GPIO11 is a trap.** ESPHome's C3 validator rejects GPIO12–17 but **accepts GPIO11**, whose pad
  is VDD_SPI. If it ends up on the schematic, nothing in the toolchain will complain and the board
  will fail on the bench. Add it to the project's own pin blacklist.
- **Reserve GPIO18/19 for USB.** They are the native USB-Serial-JTAG pins and the only recovery
  path on a sealed in-wall unit that has lost its firmware. ESPHome only *warns* if you reuse them.
- **UART budget.** BL0940 is 4800 baud and LD2450 is 256000 baud (hardware UART strongly
  recommended); the ESP32-C3 has 2 UARTs, and GPIO20/21 are the default console. A device carrying
  both a meter and a radar has no UART left for a logger on GPIO20/21 — plan on the USB-CDC console
  or `logger: baud_rate: 0`.

---

## Explicitly unverified

Listed here rather than buried, because an unverified claim in this document would be worse than an
admitted gap.

1. **ESP32-C3-MINI-1 module pinout** — whether GPIO11 (and GPIO12–17) are bonded out at all on the
   module Veyviz uses. The Espressif module datasheet PDF is on `espressif.com`, which this sandbox
   cannot reach. The chip-level facts (GPIO11 = VDD_SPI pad, GPIO12–17 = SPI flash) are verified
   from ESP-IDF source; the module-level bonding is not.
2. **The exact strapping *function* of GPIO2 on the ESP32-C3.** Both ESP-IDF and ESPHome confirm it
   *is* a strapping pin; I could not reach the ESP32-C3 datasheet's "Strapping Pins" table to state
   what it selects. Treat it as "strapping, avoid" and confirm against the datasheet before
   committing a schematic.
3. **Whether any ESPHome CLI command emits a compiled entity list directly** (see §E above). The
   two candidate approaches are described; neither was executed here.
4. **Veyviz's actual schematic and pin assignment.** Not present in this repo; the pin-budget
   arithmetic in §9 is against the verified C3 pin map, not against a real board.
5. **The project brief itself.** `docs/` was empty at audit time; §9 audits the claims as quoted in
   the task.
6. **Behaviour of the device-specific virtual devices.** `sim/devices/__init__.py` imports
   `db_module`, `gate_node`, `metering` (`BL0940`), `presence_node`, `switch_module` and
   `utility_node`, none of which existed on disk during this audit — other agents are still writing
   them. The BL0940 and mmwave findings above are against the *planned* entity names given in the
   task, not against code.
