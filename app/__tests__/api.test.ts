/**
 * The shared API client.
 *
 * Two things this file is really about:
 *
 * 1. **There is one control path.** `POST /api/v1/command` exists on the hub
 *    and the app must never use it, because the gate that discards
 *    undeliverable commands sits on the WebSocket path and nowhere else. The
 *    refusal is tested in every spelling of the route, because "we agreed not
 *    to" is not an enforcement mechanism.
 * 2. **The hub's JSON is translated once.** Snake_case, missing fields and
 *    nulls are dealt with here so that no screen ever renders `undefined`, and
 *    so that a hub-side rename breaks a compile rather than a tile.
 */

import * as fs from 'fs';
import * as path from 'path';

import * as coerce from '../src/api/coerce';
import * as shellParse from '../src/screens/shell/parse';
import * as businessApi from '../src/business/api';
import {
  ControlPathViolationError,
  ControlUnavailableError,
  HttpError,
  VirtualClock,
  type ErrorCode,
} from '../src/connection';
import { RestClient, VeyvizClient, assertNotControl } from '../src/api';
import { en } from '../src/i18n';
import { FakeHub, fakeFetch, off, reading, settle } from './support/fakes';

const HUB_LAN = '192.168.1.20:8123';
const BASE = `http://${HUB_LAN}/api/v1`;
const RELAY = 'sw_bed1.relay1';
const TOKEN = 'a-site-token-of-real-length';

type Routes = Record<string, { kind: 'json'; status: number; body: unknown }>;

function makeClient(routes: Routes = {}) {
  const hub = new FakeHub({
    site: 'valiyaveedu',
    token: TOKEN,
    states: { [RELAY]: off(), 'utility_pump.tank_level': reading(62) },
  });
  const clock = new VirtualClock(1_000_000);
  const fetch = fakeFetch({ hubs: { [HUB_LAN]: { site: 'valiyaveedu' } }, routes });
  const client = new VeyvizClient({
    webSocketFactory: hub.factory(),
    fetchImpl: fetch.impl,
    token: TOKEN,
    siteName: 'valiyaveedu',
    local: { lastKnown: HUB_LAN },
    remote: null,
    clock,
  });
  return { client, hub, clock, fetch };
}

async function connected(routes: Routes = {}) {
  const rig = makeClient(routes);
  rig.client.start();
  await settle();
  expect(rig.client.status().state).toBe('local');
  return rig;
}

function json(body: unknown, status = 200) {
  return { kind: 'json' as const, status, body };
}

// =====================================================================
// One control path
// =====================================================================

describe('REST refuses to carry a control command', () => {
  test('every spelling of the route is refused', () => {
    for (const path of [
      '/command',
      'command',
      '/api/v1/command',
      '/command?key=sw_bed1.relay1',
      '/command/',
    ]) {
      expect(() => assertNotControl('POST', path)).toThrow(ControlPathViolationError);
    }
  });

  test('routes that merely look like it are allowed through', () => {
    for (const path of ['/commands', '/diagnostics', '/provision/devices', '/state/sw.relay1']) {
      expect(() => assertNotControl('GET', path)).not.toThrow();
    }
  });

  test('the client refuses at call time, before any socket work', async () => {
    const rig = await connected();
    await expect(rig.client.rest.post('/command', { key: RELAY, state: true })).rejects.toBeInstanceOf(
      ControlPathViolationError,
    );
    expect(rig.fetch.urls.some((url) => url.includes('/command'))).toBe(false);
    rig.client.stop();
  });

  test('a real control command goes over the socket and never over HTTP', async () => {
    const rig = await connected();
    const result = await rig.client.setSwitch(RELAY, true);

    expect(result.state).toEqual({ value: true, available: true });
    expect(rig.hub.commandsFor(RELAY)).toEqual([{ key: RELAY, command: { state: true } }]);
    expect(rig.fetch.urls.filter((url) => url.includes('command'))).toEqual([]);
    rig.client.stop();
  });

  test('offline, control is refused and reads have nowhere to go', async () => {
    const rig = await connected();
    rig.hub.dropAll('wifi off');
    await settle();

    expect(rig.client.canControl).toBe(false);
    await expect(rig.client.setSwitch(RELAY, true)).rejects.toBeInstanceOf(
      ControlUnavailableError,
    );
    // REST has no endpoint to talk to either -- and says so rather than
    // silently using a stale base URL from the last connection.
    await expect(rig.client.entities()).rejects.toBeInstanceOf(HttpError);
    rig.client.stop();
  });
});

// =====================================================================
// Typed control helpers
// =====================================================================

describe('control helpers', () => {
  test('brightness and cover position are clamped to 0..1', async () => {
    const hub = new FakeHub({
      site: 'valiyaveedu',
      token: TOKEN,
      states: { 'sw_living.light1': off(), 'gate_main.barrier': off() },
    });
    const clock = new VirtualClock();
    const fetch = fakeFetch({ hubs: { [HUB_LAN]: { site: 'valiyaveedu' } } });
    const client = new VeyvizClient({
      webSocketFactory: hub.factory(),
      fetchImpl: fetch.impl,
      token: TOKEN,
      siteName: 'valiyaveedu',
      local: { lastKnown: HUB_LAN },
      remote: null,
      clock,
    });
    client.start();
    await settle();

    await client.setLight('sw_living.light1', { on: true, brightness: 4.2 });
    await client.setCover('gate_main.barrier', -1);
    expect(hub.commands).toEqual([
      { key: 'sw_living.light1', command: { state: true, brightness: 1 } },
      { key: 'gate_main.barrier', command: { position: 0 } },
    ]);
    client.stop();
  });

  test('a light with no brightness sends no brightness field', async () => {
    const rig = await connected();
    await rig.client.setLight(RELAY, { on: false });
    expect(rig.hub.commandsFor(RELAY)).toEqual([{ key: RELAY, command: { state: false } }]);
    rig.client.stop();
  });

  test('numbers and buttons go through the same one door', async () => {
    const hub = new FakeHub({
      site: 'valiyaveedu',
      token: TOKEN,
      states: { 'sw_living.fan_speed': reading(2), 'gate_main.open_button': off() },
    });
    const clock = new VirtualClock();
    const fetch = fakeFetch({ hubs: { [HUB_LAN]: { site: 'valiyaveedu' } } });
    const client = new VeyvizClient({
      webSocketFactory: hub.factory(),
      fetchImpl: fetch.impl,
      token: TOKEN,
      siteName: 'valiyaveedu',
      local: { lastKnown: HUB_LAN },
      remote: null,
      clock,
    });
    client.start();
    await settle();

    await client.setNumber('sw_living.fan_speed', 3);
    await client.pressButton('gate_main.open_button');
    expect(hub.commands).toEqual([
      { key: 'sw_living.fan_speed', command: { state: 3 } },
      { key: 'gate_main.open_button', command: { press: true } },
    ]);

    // And every one of them was refused the moment the link went.
    hub.dropAll('gate lost power');
    await settle();
    await expect(client.setNumber('sw_living.fan_speed', 1)).rejects.toBeInstanceOf(
      ControlUnavailableError,
    );
    await expect(client.pressButton('gate_main.open_button')).rejects.toBeInstanceOf(
      ControlUnavailableError,
    );
    expect(hub.commands).toHaveLength(2);
    client.stop();
  });

  test('resync pulls the whole state map back over the live link', async () => {
    const rig = await connected();
    rig.hub.states.set('utility_pump.tank_level', reading(31));
    await rig.client.resync();
    await settle();
    expect(rig.client.read('utility_pump.tank_level').value).toBe(31);
    expect(rig.client.endpoint()?.path).toBe('local');
    rig.client.stop();
  });
});

// =====================================================================
// Reads
// =====================================================================

describe('reads', () => {
  test('entities are split into device and entity and sorted', async () => {
    const rig = await connected({
      [`${BASE}/entities`]: json({
        ok: true,
        entities: {
          'utility_pump.tank_level': 'sensor',
          'sw_bed1.relay1': 'switch',
        },
      }),
    });

    expect(await rig.client.entities()).toEqual([
      { key: 'sw_bed1.relay1', device: 'sw_bed1', entity: 'relay1', kind: 'switch' },
      {
        key: 'utility_pump.tank_level',
        device: 'utility_pump',
        entity: 'tank_level',
        kind: 'sensor',
      },
    ]);
    rig.client.stop();
  });

  test('an entity kind this build has never heard of is kept, not rejected', async () => {
    const rig = await connected({
      [`${BASE}/entities`]: json({ ok: true, entities: { 'x.y': 'valve_from_2027' } }),
    });
    expect((await rig.client.entities())[0]?.kind).toBe('valve_from_2027');
    rig.client.stop();
  });

  test('alerts keep their tier and their rupees', async () => {
    const rig = await connected({
      [`${BASE}/alerts`]: json({
        ok: true,
        alerts: [
          {
            type: 'slab_crossing',
            tier: 'financial',
            message: 'April will cross 250 units.',
            at: '2026-04-10T09:00:00+05:30',
            rupees: 1840.5,
            detail: { projected_units: 283 },
          },
          { type: 'odd', tier: 'nonsense-tier', message: 'hmm' },
        ],
      }),
    });

    const alerts = await rig.client.alerts();
    expect(alerts[0]).toEqual({
      type: 'slab_crossing',
      tier: 'financial',
      message: 'April will cross 250 units.',
      at: '2026-04-10T09:00:00+05:30',
      site: null,
      room: null,
      rupees: 1840.5,
      detail: { projected_units: 283 },
    });
    // An unrecognised tier degrades to the quietest one. It must never be
    // promoted into something that can wake somebody at 3am.
    expect(alerts[1]?.tier).toBe('informational');
    rig.client.stop();
  });

  test('health reports degraded without pretending it is down', async () => {
    const rig = await connected({
      [`${BASE}/health`]: json({
        ok: true,
        status: 'degraded',
        site: 'valiyaveedu',
        at: '2026-04-12T21:14:00+05:30',
        devices_total: 4,
        devices_connected: 3,
        provisioned: true,
      }),
    });
    expect(await rig.client.health()).toEqual({
      status: 'degraded',
      site: 'valiyaveedu',
      at: '2026-04-12T21:14:00+05:30',
      devicesTotal: 4,
      devicesConnected: 3,
      provisioned: true,
    });
    rig.client.stop();
  });

  test('diagnostics flattens the device map and keeps the drop reasons', async () => {
    const rig = await connected({
      [`${BASE}/diagnostics`]: json({
        ok: true,
        site: 'valiyaveedu',
        at: null,
        devices: {
          sw_bed1: { connected: true, connects: 3, drops: 2, last_drop_reason: null },
          utility_pump: {
            connected: false,
            connects: 9,
            drops: 8,
            last_drop_reason: 'read timeout',
          },
        },
        entities: 42,
        modules: { rules: { fired: 7 } },
        store_rows: { events: 1200, samples: 88000 },
        sessions: 1,
        subscribers: 1,
        commands_served: 12,
        requests_served: 40,
        rejected: 0,
      }),
    });

    const diagnostics = await rig.client.diagnostics();
    expect(diagnostics.at).toBeNull();
    expect(diagnostics.entityCount).toBe(42);
    expect(diagnostics.storeRows).toEqual({ events: 1200, samples: 88000 });
    expect(diagnostics.devices).toEqual([
      { name: 'sw_bed1', connected: true, connects: 3, drops: 2, lastDropReason: null },
      {
        name: 'utility_pump',
        connected: false,
        connects: 9,
        drops: 8,
        lastDropReason: 'read timeout',
      },
    ]);
    rig.client.stop();
  });

  test('a missing field becomes an explicit null, never undefined', async () => {
    const rig = await connected({
      [`${BASE}/diagnostics`]: json({ ok: true }),
    });
    const diagnostics = await rig.client.diagnostics();
    expect(diagnostics.site).toBe('');
    expect(diagnostics.at).toBeNull();
    expect(diagnostics.devices).toEqual([]);
    expect(diagnostics.storeRows).toBeNull();
    expect(Object.values(diagnostics)).not.toContain(undefined);
    rig.client.stop();
  });

  test('an error body from the hub becomes a typed HttpError', async () => {
    const rig = await connected({
      [`${BASE}/alerts`]: json({ ok: false, error: 'unauthorised' }, 401),
    });
    await expect(rig.client.alerts()).rejects.toMatchObject({
      code: 'unauthorised',
      status: 401,
      messageKey: 'error.unauthorised',
    });
    rig.client.stop();
  });
});

// =====================================================================
// Provisioning
// =====================================================================

describe('provisioning', () => {
  test('a device is added with its key, and the key never comes back', async () => {
    const rig = await connected({
      [`${BASE}/provision/devices`]: json({
        ok: true,
        device: {
          name: 'sw_bed1',
          host: '192.168.1.31',
          device_type: 'switch4',
          room: 'bed1',
          encryption_key_set: true,
          added_at: '2026-04-12T10:00:00+05:30',
        },
      }),
    });

    const device = await rig.client.addDevice({
      name: 'sw_bed1',
      host: '192.168.1.31',
      deviceType: 'switch4',
      room: 'bed1',
      encryptionKey: 'base64-key-material',
    });

    expect(device).toEqual({
      name: 'sw_bed1',
      host: '192.168.1.31',
      deviceType: 'switch4',
      room: 'bed1',
      encryptionKeySet: true,
      addedAt: '2026-04-12T10:00:00+05:30',
    });
    expect(Object.keys(device)).not.toContain('encryptionKey');
    rig.client.stop();
  });

  test('provision status surfaces the first-run window', async () => {
    const rig = await connected({
      [`${BASE}/provision/status`]: json({
        ok: true,
        provisioned: false,
        site: 'site',
        devices: 0,
        token_set: false,
        first_run_window_open: true,
      }),
    });
    expect(await rig.client.provisionStatus()).toEqual({
      provisioned: false,
      site: 'site',
      devices: 0,
      tokenSet: false,
      firstRunWindowOpen: true,
    });
    rig.client.stop();
  });

  test('a short site token is refused before the round trip', async () => {
    const rig = await connected();
    await expect(rig.client.setToken('short')).rejects.toThrow(/at least 16 characters/);
    expect(rig.fetch.urls.some((url) => url.includes('provision/token'))).toBe(false);
    rig.client.stop();
  });

  test('provisioned devices are listed, and one can be removed', async () => {
    const rig = await connected({
      [`${BASE}/provision/devices`]: json({
        ok: true,
        devices: {
          utility_pump: { host: '192.168.1.34', device_type: 'utility', room: null },
          sw_bed1: {
            host: '192.168.1.31',
            device_type: 'switch4',
            room: 'bed1',
            encryption_key_set: true,
            added_at: '2026-04-12T10:00:00+05:30',
          },
        },
      }),
      [`${BASE}/provision/devices/sw_bed1`]: json({ ok: true, removed: 'sw_bed1' }),
    });

    const devices = await rig.client.provisionedDevices();
    expect(devices.map((device) => device.name)).toEqual(['sw_bed1', 'utility_pump']);
    expect(devices[1]).toEqual({
      name: 'utility_pump',
      host: '192.168.1.34',
      deviceType: 'utility',
      room: null,
      encryptionKeySet: false,
      addedAt: null,
    });

    await expect(rig.client.removeDevice('sw_bed1')).resolves.toBeUndefined();
    expect(rig.fetch.urls).toContain(`${BASE}/provision/devices/sw_bed1`);
    rig.client.stop();
  });

  test('a site patch sends only the fields given, in the hub spelling', async () => {
    const bodies: unknown[] = [];
    const clock = new VirtualClock();
    const rest = new RestClient({
      endpoint: () => ({ httpUrl: BASE }) as never,
      token: TOKEN,
      clock,
      fetchImpl: (url, init) => {
        bodies.push(init?.body === undefined ? null : JSON.parse(init.body));
        return Promise.resolve({
          ok: true,
          status: 200,
          text: () =>
            Promise.resolve(
              JSON.stringify({ ok: true, site: { name: 'Valiya Veedu', billing_cycle: 'bimonthly' } }),
            ),
        });
      },
    });

    await rest.put('/provision/site', { name: 'Valiya Veedu', billing_cycle: 'bimonthly' });
    expect(bodies).toEqual([{ name: 'Valiya Veedu', billing_cycle: 'bimonthly' }]);
  });

  test('setSite writes then reads back, so the screen shows what the hub kept', async () => {
    const rig = await connected({
      [`${BASE}/provision/site`]: json({
        ok: true,
        site: { name: 'Valiya Veedu', billing_cycle: 'bimonthly' },
      }),
    });
    const site = await rig.client.setSite({ name: 'Valiya Veedu', billingCycle: 'bimonthly' });
    expect(site).toEqual({
      name: 'Valiya Veedu',
      lat: null,
      lon: null,
      timezone: null,
      tariff: null,
      billingCycle: 'bimonthly',
    });
    rig.client.stop();
  });

  test('the site record round-trips through snake_case', async () => {
    const rig = await connected({
      [`${BASE}/provision/site`]: json({
        ok: true,
        site: {
          name: 'Valiya Veedu',
          lat: 10.0159,
          lon: 76.3419,
          timezone: 'Asia/Kolkata',
          tariff: 'kseb-domestic',
          billing_cycle: 'bimonthly',
        },
      }),
    });
    expect(await rig.client.site()).toEqual({
      name: 'Valiya Veedu',
      lat: 10.0159,
      lon: 76.3419,
      timezone: 'Asia/Kolkata',
      tariff: 'kseb-domestic',
      billingCycle: 'bimonthly',
    });
    rig.client.stop();
  });
});

// =====================================================================
// The REST client itself
// =====================================================================

describe('the REST client', () => {
  test('follows the active endpoint rather than caching a base URL', async () => {
    let endpoint: { httpUrl: string } | null = null;
    const clock = new VirtualClock();
    const fetch = fakeFetch({});
    const rest = new RestClient({
      endpoint: () => endpoint as never,
      token: TOKEN,
      clock,
      fetchImpl: fetch.impl,
    });

    expect(() => rest.urlFor('/health')).toThrow(HttpError);

    endpoint = { httpUrl: 'https://tunnel.veyviz.in/site/valiyaveedu/api/v1' };
    expect(rest.urlFor('/health')).toBe(
      'https://tunnel.veyviz.in/site/valiyaveedu/api/v1/health',
    );

    // The app is promoted to the LAN mid-screen. The very next read must go
    // there, not to the tunnel.
    endpoint = { httpUrl: BASE };
    expect(rest.urlFor('health')).toBe(`${BASE}/health`);
  });

  test('presents the site token as a bearer token', async () => {
    const clock = new VirtualClock();
    const seen: { url: string; headers?: Record<string, string> }[] = [];
    const rest = new RestClient({
      endpoint: () => ({ httpUrl: BASE }) as never,
      token: TOKEN,
      clock,
      fetchImpl: (url, init) => {
        seen.push({ url, headers: init?.headers });
        return Promise.resolve({
          ok: true,
          status: 200,
          text: () => Promise.resolve('{"ok":true}'),
        });
      },
    });
    await rest.get('/health');
    expect(seen[0]?.headers?.['Authorization']).toBe(`Bearer ${TOKEN}`);
  });

  test('a hub that never answers fails on the clock, not on the OS', async () => {
    const clock = new VirtualClock();
    const fetch = fakeFetch({
      routes: { [`${BASE}/health`]: { kind: 'blackhole' } },
    });
    const rest = new RestClient({
      endpoint: () => ({ httpUrl: BASE }) as never,
      token: null,
      clock,
      fetchImpl: fetch.impl,
      timeoutMs: 8000,
    });
    const pending = rest.get('/health');
    clock.advance(8001);
    await expect(pending).rejects.toThrow(/within 8000 ms/);
  });

  test('a body that is not JSON is an error, not a silent empty object', async () => {
    const clock = new VirtualClock();
    const rest = new RestClient({
      endpoint: () => ({ httpUrl: BASE }) as never,
      token: null,
      clock,
      fetchImpl: () =>
        Promise.resolve({
          ok: true,
          status: 200,
          text: () => Promise.resolve('<html>router login page</html>'),
        }),
    });
    await expect(rest.get('/health')).rejects.toThrow(/did not answer with JSON/);
  });
});

// =====================================================================
// Errors are sayable
// =====================================================================

describe('errors', () => {
  test('every error code has a message a screen can render', () => {
    const codes: ErrorCode[] = [
      'offline',
      'not-connected',
      'link-lost',
      'timeout',
      'rejected',
      'unauthorised',
      'device-offline',
      'no-such-entity',
      'bad-key',
      'protocol',
      'http',
      'control-path-violation',
    ];
    for (const code of codes) {
      const key = `error.${code}`;
      expect(Object.keys(en)).toContain(key);
      expect(en[key as keyof typeof en].length).toBeGreaterThan(0);
    }
  });

  test('a discarded command says so in words, twice over', async () => {
    const rig = await connected();
    rig.hub.dropAll('wifi off');
    await settle();

    const error = await rig.client.setSwitch(RELAY, true).catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(ControlUnavailableError);
    const message = (error as Error).message;
    expect(message).toMatch(/discarded/);
    expect(message).toMatch(/nothing is queued/);
    expect(en['error.offline']).toMatch(/Nothing was sent/);
    rig.client.stop();
  });
});

// =====================================================================
// One coercion layer, not three
// =====================================================================

describe('wire coercion', () => {
  /**
   * `src/api/client.ts`, `src/screens/shell/parse.ts` and
   * `src/business/api.ts` each carried a private copy of these functions.
   * Three copies of a total function look harmless, and this set was not:
   * `asNullableString` returned `null` for `""` in two of them and `""` in the
   * third, so the same byte on the wire rendered as "Unknown" on one screen
   * and as a blank label on another. A duplicated coercion layer does not
   * break, it disagrees, and nothing fails until a customer reads it.
   */
  const HELPERS = [
    'asRecord',
    'asArray',
    'asString',
    'asNullableString',
    'asNumber',
    'asNullableNumber',
    'asBoolean',
    'asTriState',
    'asNumberRecord',
    'asEpochMs',
  ];

  test('nothing outside src/api/coerce.ts declares one of them', () => {
    const roots = ['src/api', 'src/screens', 'src/business', 'src/installer', 'src/components'];
    const offenders: string[] = [];
    const declaration = new RegExp(
      `^\\s*(?:export\\s+)?(?:function|const)\\s+(${HELPERS.join('|')})\\b`,
    );
    const walk = (dir: string): string[] => {
      const out: string[] = [];
      for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
        const full = path.join(dir, entry.name);
        if (entry.isDirectory()) out.push(...walk(full));
        else if (/\.tsx?$/.test(entry.name)) out.push(full);
      }
      return out;
    };
    const home = path.join(__dirname, '..', 'src', 'api', 'coerce.ts');
    for (const root of roots) {
      for (const file of walk(path.join(__dirname, '..', root))) {
        if (path.resolve(file) === path.resolve(home)) continue;
        const lines = fs.readFileSync(file, 'utf8').split('\n');
        lines.forEach((line, index) => {
          const found = declaration.exec(line);
          if (found) offenders.push(`${file}:${index + 1}: ${found[1]}`);
        });
      }
    }
    expect(offenders).toEqual([]);
  });

  test('the three readers hold the same functions, not equivalent ones', () => {
    // Identity, not behaviour: two functions that behave the same today are
    // two functions that can stop behaving the same in one commit.
    expect(shellParse.asNullableString).toBe(coerce.asNullableString);
    expect(shellParse.asNumber).toBe(coerce.asNumber);
    expect(businessApi.asEpochMs).toBe(coerce.asEpochMs);
  });

  test('an empty string is absence everywhere, and it did not used to be', () => {
    expect(coerce.asNullableString('')).toBeNull();
    expect(coerce.asNullableString('  ')).toBe('  ');
    expect(coerce.asNullableString(0)).toBeNull();
    expect(coerce.asNullableString(null)).toBeNull();
  });

  test('a missing number is null and never zero', () => {
    expect(coerce.asNullableNumber(undefined)).toBeNull();
    expect(coerce.asNullableNumber(Number.NaN)).toBeNull();
    expect(coerce.asNullableNumber(Number.POSITIVE_INFINITY)).toBeNull();
    expect(coerce.asNullableNumber(0)).toBe(0);
    expect(coerce.asNumber('7', 3)).toBe(3);
  });

  test('a non-finite entry never reaches a number map', () => {
    expect(coerce.asNumberRecord({ a: 1, b: 'x', c: Number.NaN })).toEqual({ a: 1 });
  });

  test('seconds and milliseconds are told apart, in both directions', () => {
    // The vision box sends unix seconds; the hub sends ISO 8601. A seconds
    // value read as milliseconds puts an incident in January 1970.
    const iso = '2026-08-07T12:00:00.000Z';
    const ms = Date.parse(iso);
    expect(coerce.asEpochMs(iso)).toBe(ms);
    expect(coerce.asEpochMs(ms)).toBe(ms);
    expect(coerce.asEpochMs(ms / 1000)).toBe(ms);
    expect(coerce.asEpochMs('not a date')).toBe(0);
  });

  test('an unrecognised enum value takes the cautious member', () => {
    expect(coerce.asOneOf('confirmed', ['new', 'confirmed'] as const, 'new')).toBe('confirmed');
    expect(coerce.asOneOf('sideways', ['new', 'confirmed'] as const, 'new')).toBe('new');
  });
});
