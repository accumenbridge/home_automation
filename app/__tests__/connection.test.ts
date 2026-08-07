/**
 * The connection layer.
 *
 * The suite is organised around the four promises the product makes about it,
 * in decreasing order of how badly breaking one hurts:
 *
 *   1. A command that cannot be delivered now is discarded and never replayed.
 *   2. Local first, always; the cloud only when the LAN has no hub.
 *   3. Three states, and offline shows the last known values with the controls
 *      dead.
 *   4. A dead link is noticed rather than believed in.
 *
 * Everything runs on a {@link VirtualClock} and a fake socket, so the whole
 * file is a few milliseconds of host time and needs no device, no emulator and
 * no network.
 */

import {
  BadCommandError,
  CommandGate,
  ConnectionManager,
  HubSocket,
  ControlUnavailableError,
  LinkLostError,
  LOCAL_LATENCY_BUDGET_MS,
  StateStore,
  VirtualClock,
  decodeServerMessage,
  discoverLocalHub,
  hubCandidates,
  hubError,
  isEntityKey,
  platformFetch,
  platformWebSocketFactory,
  readEntityState,
  remoteEndpointFor,
  systemClock,
  type ConnectionManagerOptions,
  type ConnectionStatus,
} from '../src/connection';
import {
  FakeHub,
  FakeWebSocket,
  FakeNetwork,
  fakeFetch,
  off,
  on,
  reading,
  settle,
  unavailable,
} from './support/fakes';

const HUB_LAN = '192.168.1.20:8123';
const RELAY = 'sw_bed1.relay1';
const TANK = 'utility_pump.tank_level';

interface Rig {
  readonly manager: ConnectionManager;
  readonly hub: FakeHub;
  readonly clock: VirtualClock;
  readonly fetch: ReturnType<typeof fakeFetch>;
  readonly network: FakeNetwork;
  readonly statuses: ConnectionStatus[];
}

function makeRig(
  overrides: {
    hub?: FakeHub;
    lanHubs?: Record<string, { site: string }>;
    remote?: ConnectionManagerOptions['remote'];
    options?: Partial<ConnectionManagerOptions>;
    network?: FakeNetwork;
  } = {},
): Rig {
  const hub =
    overrides.hub ??
    new FakeHub({
      site: 'valiyaveedu',
      token: 'a-site-token-of-real-length',
      states: { [RELAY]: off(), [TANK]: reading(62), 'db_main.grid_voltage': reading(233) },
    });
  const clock = new VirtualClock(1_000_000);
  const fetch = fakeFetch({
    hubs: overrides.lanHubs ?? { [HUB_LAN]: { site: 'valiyaveedu' } },
  });
  const network = overrides.network ?? new FakeNetwork();
  const statuses: ConnectionStatus[] = [];

  const manager = new ConnectionManager({
    webSocketFactory: hub.factory(),
    fetchImpl: fetch.impl,
    token: 'a-site-token-of-real-length',
    siteName: 'valiyaveedu',
    local: { lastKnown: HUB_LAN, probeTimeoutMs: 600 },
    remote: overrides.remote ?? null,
    clock,
    network,
    ...overrides.options,
  });
  manager.onStatus((status) => statuses.push(status));
  return { manager, hub, clock, fetch, network, statuses };
}

/** Start and let the handshake complete. */
async function start(rig: Rig): Promise<void> {
  rig.manager.start();
  await settle();
}

/**
 * Move virtual time forward the way real time moves: in steps, with the
 * microtask queue drained between them.
 *
 * One `clock.advance(60_000)` would fire a heartbeat *and* its five-second
 * timeout inside the same synchronous call, before the fake hub's reply -- a
 * microtask -- ever got to run, and every link would look dead. The step has to
 * be shorter than the shortest timeout in play.
 */
async function advance(rig: Rig, totalMs: number, stepMs = 2000): Promise<void> {
  let remaining = totalMs;
  while (remaining > 0) {
    const step = Math.min(stepMs, remaining);
    rig.clock.advance(step);
    remaining -= step;
    await settle();
  }
}

// =====================================================================
// 1. THE RULE: nothing is ever queued
// =====================================================================

describe('a control command is never queued', () => {
  test('a tap while offline is refused immediately and nothing reaches the hub', async () => {
    const rig = makeRig({ lanHubs: {} }); // no hub answers anywhere
    await start(rig);

    expect(rig.manager.status().state).toBe('offline');
    expect(rig.manager.status().canControl).toBe(false);

    await expect(rig.manager.setSwitch(RELAY, true)).rejects.toBeInstanceOf(
      ControlUnavailableError,
    );

    expect(rig.hub.commands).toHaveLength(0);
    expect(rig.hub.sockets).toHaveLength(0);
    expect(rig.manager.gate.queueDepth).toBe(0);
    expect(rig.manager.gate.inFlight).toBe(0);
    expect(rig.manager.discards()).toHaveLength(1);
    expect(rig.manager.discards()[0]?.reason).toBe('offline');

    rig.manager.stop();
  });

  /**
   * THE TEST THIS FILE EXISTS FOR.
   *
   * Tap at "21:00" with no link. Reconnect. Run the clock for hours. The hub
   * must never see that command -- not on reconnect, not on the next
   * heartbeat, not ever.
   */
  test('a command discarded while offline is NOT replayed after a reconnect', async () => {
    const rig = makeRig({ lanHubs: {} });
    await start(rig);
    expect(rig.manager.status().state).toBe('offline');

    // 21:00 -- the customer taps the bedroom light. It goes nowhere.
    await expect(rig.manager.setSwitch(RELAY, true)).rejects.toThrow(/discarded/);
    expect(rig.hub.commands).toHaveLength(0);

    // The phone comes back onto the house WiFi.
    rig.fetch.hubs[HUB_LAN] = { site: 'valiyaveedu' };
    rig.manager.refresh();
    await settle();
    expect(rig.manager.status().state).toBe('local');
    expect(rig.manager.status().canControl).toBe(true);

    // Hours of heartbeats later, in the middle of the night.
    await advance(rig, 5 * 60 * 60_000);

    expect(rig.hub.commands).toHaveLength(0);
    expect(rig.hub.states.get(RELAY)).toEqual(off());
    expect(rig.manager.gate.queueDepth).toBe(0);
    expect(rig.manager.gate.inFlight).toBe(0);

    rig.manager.stop();
  });

  test('a command in flight when the link dies is discarded, not resent', async () => {
    const rig = makeRig();
    await start(rig);
    expect(rig.manager.status().state).toBe('local');

    // The frame is written the instant `command` is called; the link dies
    // before the hub gets it.
    const inFlight = rig.manager.setSwitch(RELAY, true);
    expect(rig.manager.gate.inFlight).toBe(1);
    rig.hub.dropAll('wifi dropped');

    await expect(inFlight).rejects.toBeInstanceOf(LinkLostError);
    expect(rig.manager.gate.inFlight).toBe(0);
    expect(rig.manager.gate.queueDepth).toBe(0);
    await settle();
    expect(rig.hub.commands).toHaveLength(0);

    // Reconnect and run for an hour.
    await advance(rig, 60 * 60_000);
    expect(rig.manager.status().state).toBe('local');
    expect(rig.hub.commands).toHaveLength(0);

    rig.manager.stop();
  });

  test('a command that timed out is not resent when a late reply arrives', async () => {
    const hub = new FakeHub({
      site: 'valiyaveedu',
      token: null,
      states: { [RELAY]: off() },
      offlineDevices: [],
    });
    const rig = makeRig({ hub, options: { token: null, commandTimeoutMs: 4000 } });
    await start(rig);

    // Stop the hub answering anything, so the command times out.
    const socket = rig.hub.currentSocket();
    expect(socket).toBeDefined();
    socket!.onClientFrame = null;

    const pending = rig.manager.command(RELAY, { state: true });
    rig.clock.advance(4001);
    await expect(pending).rejects.toThrow(/no answer from the hub/);
    expect(rig.manager.gate.inFlight).toBe(0);
    expect(rig.manager.gate.queueDepth).toBe(0);

    // The reply finally turns up. It must change nothing: the customer has
    // already been told it failed.
    socket!.deliver({ ok: true, op: 'command', id: 3, key: RELAY, value: true, available: true });
    await settle();
    expect(rig.manager.read(RELAY).value).toBe(false);

    rig.manager.stop();
  });

  test('the gate has no container a command can wait in', async () => {
    const clock = new VirtualClock();
    const gate = new CommandGate(clock);
    expect(gate.queueDepth).toBe(0);

    await expect(gate.send(null, RELAY, { state: true })).rejects.toBeInstanceOf(
      ControlUnavailableError,
    );
    await expect(gate.send({ ready: false, request: async () => ({}) }, RELAY, { state: true }))
      .rejects.toBeInstanceOf(ControlUnavailableError);

    expect(gate.queueDepth).toBe(0);
    expect(gate.inFlight).toBe(0);
    expect(gate.discarded).toBe(2);
    // Every discard is on the record, so the diagnostics screen can show the
    // customer that two taps failed rather than leaving them to wonder.
    expect(gate.discards().map((record) => record.reason)).toEqual(['offline', 'offline']);
  });

  test('a malformed key is refused without touching the wire', async () => {
    const rig = makeRig();
    await start(rig);
    const before = rig.hub.currentSocket()!.sent.length;

    await expect(rig.manager.command('no-dot-here', { state: true })).rejects.toBeInstanceOf(
      BadCommandError,
    );
    await expect(rig.manager.command('too.many.dots', { state: true })).rejects.toBeInstanceOf(
      BadCommandError,
    );

    expect(rig.hub.currentSocket()!.sent).toHaveLength(before);
    expect(rig.hub.commands).toHaveLength(0);
    rig.manager.stop();
  });

  test('a command the hub refuses fails visibly and is not held', async () => {
    const hub = new FakeHub({
      site: 'valiyaveedu',
      token: null,
      states: { 'utility_pump.pump': off() },
      offlineDevices: ['utility_pump'],
    });
    const rig = makeRig({ hub, options: { token: null } });
    await start(rig);

    await expect(rig.manager.setSwitch('utility_pump.pump', true)).rejects.toThrow(
      /not connected/,
    );
    expect(rig.manager.gate.queueDepth).toBe(0);
    expect(rig.manager.discards().at(-1)?.reason).toBe('refused-by-hub');

    // The device comes back. The old command must NOT fire on its own.
    hub.offlineDevices.clear();
    await advance(rig, 20 * 60_000);
    expect(hub.commands).toHaveLength(0);
    rig.manager.stop();
  });

  test('a successful command is confirmed by the hub, not assumed', async () => {
    const rig = makeRig();
    await start(rig);

    const result = await rig.manager.setSwitch(RELAY, true);
    expect(result.key).toBe(RELAY);
    expect(result.state).toEqual({ value: true, available: true });
    expect(rig.hub.commandsFor(RELAY)).toEqual([{ key: RELAY, command: { state: true } }]);
    await settle();
    expect(rig.manager.read(RELAY).value).toBe(true);
    rig.manager.stop();
  });
});

// =====================================================================
// 2. Local first. Always.
// =====================================================================

describe('local first', () => {
  test('a hub on the LAN is used directly, and no cloud socket is opened', async () => {
    const rig = makeRig({
      remote: { baseUrl: 'https://tunnel.veyviz.in', siteId: 'valiyaveedu' },
    });
    await start(rig);

    const status = rig.manager.status();
    expect(status.state).toBe('local');
    expect(status.endpoint?.path).toBe('local');
    expect(status.endpoint?.wsUrl).toBe(`ws://${HUB_LAN}/api/v1`);
    expect(rig.hub.sockets.map((socket) => socket.url)).toEqual([`ws://${HUB_LAN}/api/v1`]);
    expect(rig.hub.sockets.some((socket) => socket.url.startsWith('wss:'))).toBe(false);
    rig.manager.stop();
  });

  test('the cloud tunnel is used only when no hub answers on the LAN', async () => {
    const rig = makeRig({
      lanHubs: {},
      remote: { baseUrl: 'https://tunnel.veyviz.in', siteId: 'valiyaveedu' },
    });
    await start(rig);

    const status = rig.manager.status();
    expect(status.state).toBe('remote');
    expect(status.endpoint?.wsUrl).toBe('wss://tunnel.veyviz.in/site/valiyaveedu/api/v1');
    rig.manager.stop();
  });

  test('a tunnel link is promoted to the LAN as soon as a hub appears', async () => {
    const rig = makeRig({
      lanHubs: {},
      remote: { baseUrl: 'https://tunnel.veyviz.in', siteId: 'valiyaveedu' },
      options: { localRecheckIntervalMs: 20_000 },
    });
    await start(rig);
    expect(rig.manager.status().state).toBe('remote');
    const tunnelSocket = rig.hub.currentSocket();

    // The customer walks in the front door.
    rig.fetch.hubs[HUB_LAN] = { site: 'valiyaveedu' };
    await advance(rig, 21_000);

    const status = rig.manager.status();
    expect(status.state).toBe('local');
    expect(status.reason).toBe('promoted-to-local');
    expect(status.endpoint?.wsUrl).toBe(`ws://${HUB_LAN}/api/v1`);
    // The tunnel is dropped only after the LAN link is live, never before.
    expect(tunnelSocket?.readyState).toBe(3);
    expect(rig.manager.status().canControl).toBe(true);
    rig.manager.stop();
  });

  test('the last-known address is probed first, on its own', async () => {
    const rig = makeRig();
    await start(rig);
    expect(rig.fetch.urls[0]).toBe(`http://${HUB_LAN}/api/v1/health`);
    // One probe, because the first candidate answered.
    expect(rig.fetch.urls.filter((url) => url.endsWith('/health'))).toHaveLength(1);
    rig.manager.stop();
  });

  test('a hub belonging to a different house is not connected to', async () => {
    const rig = makeRig({ lanHubs: { [HUB_LAN]: { site: 'someone-elses-house' } } });
    await start(rig);
    expect(rig.manager.status().state).toBe('offline');
    expect(rig.hub.sockets).toHaveLength(0);
    rig.manager.stop();
  });

  test('discovery is skipped off WiFi, so cellular goes straight to the tunnel', async () => {
    const network = new FakeNetwork({ reachable: true, wifi: false });
    const rig = makeRig({
      network,
      remote: { baseUrl: 'https://tunnel.veyviz.in', siteId: 'valiyaveedu' },
    });
    await start(rig);

    expect(rig.manager.status().state).toBe('remote');
    expect(rig.fetch.urls.filter((url) => url.endsWith('/health'))).toHaveLength(0);
    rig.manager.stop();
  });

  test('candidates are ordered last-known, hostname, configured, and deduplicated', () => {
    const candidates = hubCandidates({
      lastKnown: '192.168.1.20',
      configured: ['192.168.1.20', 'veyviz.local', '10.0.0.5:9000'],
      port: 8123,
    });
    expect(candidates).toEqual([
      { authority: '192.168.1.20:8123', source: 'last-known' },
      { authority: 'veyviz.local:8123', source: 'hostname' },
      { authority: 'veyviz:8123', source: 'hostname' },
      { authority: '10.0.0.5:9000', source: 'configured' },
    ]);
  });

  test('discovery answers null rather than throwing when nothing is there', async () => {
    const clock = new VirtualClock();
    const fetch = fakeFetch({ hubs: {} });
    const found = await discoverLocalHub({
      candidates: hubCandidates({ lastKnown: '192.168.1.99' }),
      clock,
      fetchImpl: fetch.impl,
      token: null,
    });
    expect(found).toBeNull();
  });

  test('a probe that never answers gives up on the clock, not on the OS', async () => {
    const clock = new VirtualClock();
    const fetch = fakeFetch({
      routes: { 'http://192.168.1.50:8123/api/v1/health': { kind: 'blackhole' } },
      hubs: {},
    });
    const pending = discoverLocalHub({
      candidates: [{ authority: '192.168.1.50:8123', source: 'last-known' }],
      clock,
      fetchImpl: fetch.impl,
      token: null,
      timeoutMs: 600,
    });
    clock.advance(601);
    await expect(pending).resolves.toBeNull();
  });

  test('the tunnel endpoint mounts the hub API verbatim under the site', () => {
    const endpoint = remoteEndpointFor({
      baseUrl: 'https://tunnel.veyviz.in/',
      siteId: 'valiya veedu',
    });
    expect(endpoint.httpUrl).toBe('https://tunnel.veyviz.in/site/valiya%20veedu/api/v1');
    expect(endpoint.wsUrl).toBe('wss://tunnel.veyviz.in/site/valiya%20veedu/api/v1');
    expect(endpoint.path).toBe('remote');
  });
});

// =====================================================================
// 3. Three states, and what offline means
// =====================================================================

describe('the indicator', () => {
  test('has exactly three states and reports canControl with them', async () => {
    const rig = makeRig();
    await start(rig);
    expect(rig.manager.status().state).toBe('local');
    expect(rig.manager.status().canControl).toBe(true);

    rig.hub.dropAll('the hub rebooted');
    await settle();
    expect(rig.manager.status().state).toBe('offline');
    expect(rig.manager.status().canControl).toBe(false);

    for (const status of rig.statuses) {
      expect(['local', 'remote', 'offline']).toContain(status.state);
    }
    rig.manager.stop();
  });

  test('offline keeps the last known values and marks every one stale', async () => {
    const rig = makeRig();
    await start(rig);
    expect(rig.manager.read(TANK)).toMatchObject({ value: 62, available: true, stale: false });

    rig.hub.dropAll('wifi dropped');
    await settle();

    const tank = rig.manager.read(TANK);
    expect(tank.value).toBe(62); // still shown
    expect(tank.available).toBe(true); // it was a real measurement
    expect(tank.stale).toBe(true); // and it is no longer current
    expect(rig.manager.status().canControl).toBe(false);
    rig.manager.stop();
  });

  test('an unavailable reading is never rendered as a number', async () => {
    const rig = makeRig();
    await start(rig);
    rig.hub.push(TANK, unavailable());
    await settle();

    const tank = rig.manager.read(TANK);
    expect(tank.available).toBe(false);
    expect(tank.value).toBeNull();
    expect(tank.value).not.toBe(0);
    rig.manager.stop();
  });

  test('an entity nobody ever mentioned reads as unknown, not as off', async () => {
    const rig = makeRig();
    await start(rig);
    const ghost = rig.manager.read('sw_kitchen.relay4');
    expect(ghost.available).toBe(false);
    expect(ghost.value).toBeNull();
    rig.manager.stop();
  });

  test('state pushes reach subscribers as batches of what actually changed', async () => {
    const rig = makeRig();
    await start(rig);
    const batches: string[][] = [];
    rig.manager.onStates((changed) => batches.push([...changed.keys()]));

    rig.hub.push(TANK, reading(58));
    await settle();
    expect(batches).toEqual([[TANK]]);

    // The same value again is not a change and must not repaint the screen.
    rig.hub.push(TANK, reading(58));
    await settle();
    expect(batches).toEqual([[TANK]]);
    rig.manager.stop();
  });

  test('notifications from the hub are delivered to listeners', async () => {
    const rig = makeRig();
    await start(rig);
    const seen: unknown[] = [];
    rig.manager.onNotification((notification) => seen.push(notification));

    rig.hub.notify({ type: 'tank_low', tier: 'safety', message: 'The sump is empty.' });
    await settle();
    expect(seen).toEqual([
      { type: 'tank_low', tier: 'safety', message: 'The sump is empty.' },
    ]);
    rig.manager.stop();
  });
});

// =====================================================================
// 4. A dead link is noticed
// =====================================================================

describe('link health', () => {
  test('an unanswered heartbeat closes the link and disables the controls', async () => {
    const rig = makeRig({
      options: { heartbeatIntervalMs: 15_000, heartbeatTimeoutMs: 5000 },
    });
    await start(rig);
    expect(rig.manager.status().state).toBe('local');

    // The socket stays "open" but the hub has stopped answering. This is the
    // case that would otherwise leave the indicator on Local while every tap
    // vanished.
    rig.hub.ignorePing = true;
    rig.clock.advance(15_001);
    await settle();
    rig.clock.advance(5001);
    await settle();

    expect(rig.manager.status().state).toBe('offline');
    expect(rig.manager.status().canControl).toBe(false);
    expect(rig.manager.status().reason).toBe('heartbeat-timeout');
    rig.manager.stop();
  });

  test('a healthy heartbeat measures the round trip against the local budget', async () => {
    const rig = makeRig({ options: { heartbeatIntervalMs: 15_000 } });
    await start(rig);

    // Fire the heartbeat, let 40 ms of clock pass, then let the pong land.
    rig.clock.advance(15_000);
    rig.clock.advance(40);
    await settle();

    const status = rig.manager.status();
    expect(status.latencyMs).toBe(40);
    expect(status.latencyMs).toBeLessThanOrEqual(LOCAL_LATENCY_BUDGET_MS);
    expect(status.withinLocalBudget).toBe(true);
    rig.manager.stop();
  });

  test('a local link slower than the budget is reported rather than hidden', async () => {
    const rig = makeRig({ options: { heartbeatIntervalMs: 15_000, heartbeatTimeoutMs: 5000 } });
    await start(rig);

    rig.clock.advance(15_000);
    rig.clock.advance(400);
    await settle();

    expect(rig.manager.status().latencyMs).toBe(400);
    expect(rig.manager.status().withinLocalBudget).toBe(false);
    // Still usable: slow is not broken, and the customer keeps their controls.
    expect(rig.manager.status().state).toBe('local');
    expect(rig.manager.status().canControl).toBe(true);
    rig.manager.stop();
  });

  test('reconnect backs off, and the radio coming back cancels the wait', async () => {
    const rig = makeRig({ lanHubs: {} });
    await start(rig);
    expect(rig.manager.status().state).toBe('offline');
    const firstRetry = rig.manager.status().retryAt;
    expect(firstRetry).not.toBeNull();

    rig.clock.advance(500);
    await settle();
    expect(rig.manager.status().attempt).toBeGreaterThan(1);

    // The hub appears and the OS reports WiFi back: no waiting out the backoff.
    rig.fetch.hubs[HUB_LAN] = { site: 'valiyaveedu' };
    rig.network.set({ reachable: true, wifi: true });
    await settle();
    expect(rig.manager.status().state).toBe('local');
    rig.manager.stop();
  });

  test('losing the network drops the link and disables the controls at once', async () => {
    const rig = makeRig();
    await start(rig);
    expect(rig.manager.status().state).toBe('local');

    rig.network.set({ reachable: false, wifi: false });
    await settle();
    expect(rig.manager.status().state).toBe('offline');
    expect(rig.manager.status().canControl).toBe(false);

    await expect(rig.manager.setSwitch(RELAY, true)).rejects.toBeInstanceOf(
      ControlUnavailableError,
    );
    expect(rig.hub.commands).toHaveLength(0);
    rig.manager.stop();
  });

  test('a refused handshake does not leave the app believing it is connected', async () => {
    const hub = new FakeHub({ site: 'valiyaveedu', token: 'the-real-site-token-x', refuseHello: true });
    const rig = makeRig({ hub });
    await start(rig);
    expect(rig.manager.status().state).toBe('offline');
    expect(rig.manager.status().canControl).toBe(false);
    rig.manager.stop();
  });

  test('stop() ends everything and schedules nothing', async () => {
    const rig = makeRig();
    await start(rig);
    expect(rig.manager.status().state).toBe('local');

    rig.manager.stop();
    expect(rig.manager.status().state).toBe('offline');
    expect(rig.manager.status().reason).toBe('stopped');

    const before = rig.hub.sockets.length;
    await advance(rig, 10 * 60_000);
    expect(rig.hub.sockets).toHaveLength(before);
    expect(rig.clock.pendingTimers).toBe(0);
  });

  test('resync asks the hub for everything again over the live link', async () => {
    const rig = makeRig();
    await start(rig);

    // The phone was asleep and missed a push.
    rig.hub.states.set(TANK, reading(31));
    await rig.manager.resync();
    await settle();
    expect(rig.manager.read(TANK).value).toBe(31);

    rig.hub.dropAll('asleep too long');
    await settle();
    await expect(rig.manager.resync()).rejects.toBeInstanceOf(ControlUnavailableError);
    rig.manager.stop();
  });
});

// =====================================================================
// 5. The pieces underneath
// =====================================================================

describe('the wire protocol', () => {
  test('a reply is correlated by id and a push is not', () => {
    const reply = decodeServerMessage(
      JSON.stringify({ ok: true, op: 'command', id: 7, key: RELAY, value: true, available: true }),
    );
    expect(reply.kind).toBe('reply');
    expect(reply.kind === 'reply' && reply.id).toBe(7);

    const push = decodeServerMessage(
      JSON.stringify({ op: 'state', key: RELAY, value: true, available: true }),
    );
    expect(push.kind).toBe('state');
  });

  test('an op the app has never heard of is ignored, not fatal', () => {
    expect(decodeServerMessage(JSON.stringify({ op: 'weather_from_2027' })).kind).toBe('unknown');
    expect(decodeServerMessage('this is not JSON').kind).toBe('unknown');
    expect(decodeServerMessage('[]').kind).toBe('unknown');
  });

  test('availability is never upgraded by the app', () => {
    // The hub says unavailable while sending a number anyway. The hub wins.
    expect(readEntityState({ value: 3, available: false })).toEqual({
      value: 3,
      available: false,
    });
    // A null value cannot be available whatever the flag claims.
    expect(readEntityState({ value: null, available: true })).toEqual({
      value: null,
      available: false,
    });
    // No flag at all: derived from the value, as `encode_state` does.
    expect(readEntityState({ value: 12 })).toEqual({ value: 12, available: true });
  });

  test('entity keys are exactly device.entity', () => {
    expect(isEntityKey('sw_bed1.relay1')).toBe(true);
    expect(isEntityKey('sw_bed1')).toBe(false);
    expect(isEntityKey('a.b.c')).toBe(false);
    expect(isEntityKey('.relay1')).toBe(false);
    expect(isEntityKey('sw_bed1.')).toBe(false);
    expect(isEntityKey(7)).toBe(false);
  });
});

describe('the state store', () => {
  test('keeps values across a disconnect and marks them stale together', () => {
    const store = new StateStore();
    store.applySnapshot(new Map([[TANK, reading(62)], [RELAY, on()]]), 100);
    expect(store.stale).toBe(false);

    const changed = store.markStale();
    expect([...changed.keys()].sort()).toEqual([RELAY, TANK].sort());
    expect(store.read(TANK)).toMatchObject({ value: 62, stale: true });
    expect(store.stale).toBe(true);

    // A fresh push clears staleness for that entity.
    store.apply(TANK, reading(58), 200);
    expect(store.read(TANK)).toMatchObject({ value: 58, stale: false });
  });

  test('reports no change when nothing changed, including availability', () => {
    const store = new StateStore();
    expect(store.apply(TANK, reading(62), 1)).not.toBeNull();
    expect(store.apply(TANK, reading(62), 2)).toBeNull();
    // Same value, now unavailable: that IS a change, and the screen must repaint.
    expect(store.apply(TANK, { value: 62, available: false }, 3)).not.toBeNull();
  });
});

describe('hub refusals are mapped to something a screen can act on', () => {
  test('each of the hub control-path answers gets its own code', () => {
    expect(hubError({ error: 'utility_pump is not connected' })).toMatchObject({
      code: 'device-offline',
      retryable: true,
    });
    expect(hubError({ error: "no entity 'sw_bed1.relay9' on this site" })).toMatchObject({
      code: 'no-such-entity',
      retryable: false,
    });
    expect(hubError({ error: "no device 'sw_attic' on this site" })).toMatchObject({
      code: 'no-such-entity',
    });
    expect(hubError({ error: 'unauthorised' })).toMatchObject({ code: 'unauthorised' });
    expect(hubError({ error: "key must be 'device.entity'" })).toMatchObject({ code: 'bad-key' });
    expect(hubError({})).toMatchObject({ code: 'rejected' });
    // Every one of them has an i18n key, so no screen has to invent wording.
    expect(hubError({ error: 'unauthorised' }).messageKey).toBe('error.unauthorised');
  });
});

describe('a connect that never completes', () => {
  test('gives up on the clock and lands in offline, not in limbo', async () => {
    const hub = new FakeHub({
      site: 'valiyaveedu',
      token: 'a-site-token-of-real-length',
      refuseConnection: true,
    });
    const rig = makeRig({ hub, options: { connectTimeoutMs: 4000 } });
    await start(rig);

    // The TCP connect is still hanging. There is no `connecting` state, and
    // that is the point: the controls are dead throughout.
    expect(rig.manager.status().state).toBe('offline');
    expect(rig.manager.status().canControl).toBe(false);

    rig.clock.advance(4001);
    await settle();
    expect(rig.manager.status().state).toBe('offline');
    expect(rig.manager.status().lastError).toMatch(/within 4000 ms/);
    rig.manager.stop();
  });
});

describe('the socket itself', () => {
  /** A socket wired to a one-line hub that answers whatever the test says. */
  async function openSocket(
    respond: (frame: Record<string, unknown>) => Record<string, unknown> | null = (frame) =>
      frame['op'] === 'hello'
        ? { ok: true, op: 'hello', site: 'valiyaveedu' }
        : { ok: true, op: 'subscribe', states: { [RELAY]: off() } },
  ) {
    const clock = new VirtualClock();
    let created: FakeWebSocket | null = null;
    const opening = HubSocket.open({
      url: 'ws://192.168.1.20:8123/api/v1',
      token: null,
      clock,
      webSocketFactory: (url) => {
        created = new FakeWebSocket(url);
        created.onClientFrame = (frame) => {
          const reply = respond(frame);
          if (reply !== null) {
            created?.deliver({ ...reply, id: frame['id'] });
          }
        };
        created.acceptConnection();
        return created;
      },
    });
    await settle();
    return { opening, clock, ws: created as unknown as FakeWebSocket };
  }

  test('a socket that closes mid-connect rejects rather than hanging', async () => {
    const clock = new VirtualClock();
    let created: FakeWebSocket | null = null;
    const opening = HubSocket.open({
      url: 'ws://192.168.1.20:8123/api/v1',
      token: null,
      clock,
      webSocketFactory: (url) => {
        created = new FakeWebSocket(url);
        return created;
      },
    });
    (created as unknown as FakeWebSocket).serverClose('the router rebooted');
    await expect(opening).rejects.toBeInstanceOf(LinkLostError);
  });

  test('a refused subscription is a failed connection, not a silent blank screen', async () => {
    const { opening } = await openSocket((frame) =>
      frame['op'] === 'hello'
        ? { ok: true, op: 'hello', site: 'valiyaveedu' }
        : { ok: false, op: 'subscribe', error: 'too many subscribers' },
    );
    await expect(opening).rejects.toThrow(/too many subscribers/);
  });

  test('a request after the link closed rejects instead of writing to a dead socket', async () => {
    const { opening, ws } = await openSocket();
    const { socket } = await opening;
    expect(socket.ready).toBe(true);

    ws.serverClose('wifi off');
    expect(socket.ready).toBe(false);
    expect(socket.isClosed).toBe(true);
    expect(socket.inFlight).toBe(0);
    await expect(socket.request('snapshot')).rejects.toBeInstanceOf(LinkLostError);
  });

  test('a write that throws becomes a typed failure, not an unhandled exception', async () => {
    const { opening, ws } = await openSocket();
    const { socket } = await opening;
    ws.send = () => {
      throw new Error('EPIPE');
    };
    await expect(socket.request('snapshot')).rejects.toThrow(/EPIPE/);
    expect(socket.inFlight).toBe(0);
  });

  test('a binary frame and a reply to nothing are both ignored', async () => {
    const { opening, ws } = await openSocket();
    const { socket } = await opening;

    ws.onmessage?.({ data: new Uint8Array([1, 2, 3]) });
    ws.onmessage?.({ data: JSON.stringify({ ok: true, op: 'command', id: 9999 }) });
    ws.onerror?.(new Error('advisory'));

    expect(socket.ready).toBe(true);
    expect(socket.inFlight).toBe(0);
    socket.close('done');
    socket.close('again'); // idempotent
    expect(socket.isClosed).toBe(true);
  });
});

describe('the state store, on a change of site', () => {
  test('clear() forgets everything; a disconnect never does', () => {
    const store = new StateStore();
    store.apply(TANK, reading(62), 500);
    expect(store.freshAt).toBe(500);
    store.markStale();
    expect(store.read(TANK).stale).toBe(true);

    store.markFresh();
    expect(store.stale).toBe(false);

    store.clear();
    expect(store.size).toBe(0);
    expect(store.freshAt).toBeNull();
    expect(store.read(TANK)).toEqual({ value: null, available: false, at: 0, stale: false });
  });
});

describe('the platform bindings', () => {
  test('explain themselves when the runtime has no WebSocket or fetch', () => {
    const scope = globalThis as { WebSocket?: unknown; fetch?: unknown };
    const savedSocket = scope.WebSocket;
    const savedFetch = scope.fetch;
    try {
      delete scope.WebSocket;
      delete scope.fetch;
      expect(() => platformWebSocketFactory()('ws://x/api/v1')).toThrow(
        /Pass an explicit webSocketFactory/,
      );
      return expect(platformFetch()('http://x')).rejects.toThrow(/Pass an explicit fetchImpl/);
    } finally {
      scope.WebSocket = savedSocket;
      scope.fetch = savedFetch;
    }
  });
});

describe('the virtual clock', () => {
  test('runAll drains everything however far out, and refuses a runaway', () => {
    const clock = new VirtualClock(0);
    const seen: number[] = [];
    clock.setTimeout(() => seen.push(clock.now()), 900_000);
    clock.setTimeout(() => seen.push(clock.now()), 5);
    clock.runAll();
    expect(seen).toEqual([5, 900_000]);

    const spinner = new VirtualClock(0);
    const reschedule = (): void => {
      spinner.setTimeout(reschedule, 1);
    };
    reschedule();
    expect(() => spinner.runAll(50)).toThrow(/rescheduling itself forever/);
  });

  test('the system clock is a real clock', () => {
    const before = systemClock.now();
    expect(before).toBeGreaterThan(0);
    const handle = systemClock.setTimeout(() => undefined, 60_000);
    systemClock.clearTimeout(handle);
  });

  test('fires timers in due order at their own instants', () => {
    const clock = new VirtualClock(0);
    const seen: string[] = [];
    clock.setTimeout(() => seen.push(`b@${clock.now()}`), 20);
    clock.setTimeout(() => seen.push(`a@${clock.now()}`), 10);
    clock.setTimeout(() => {
      seen.push(`c@${clock.now()}`);
      clock.setTimeout(() => seen.push(`d@${clock.now()}`), 5);
    }, 25);

    clock.advance(100);
    expect(seen).toEqual(['a@10', 'b@20', 'c@25', 'd@30']);
    expect(clock.now()).toBe(100);
    expect(clock.pendingTimers).toBe(0);
  });

  test('a cleared timer does not fire', () => {
    const clock = new VirtualClock();
    let fired = false;
    const handle = clock.setTimeout(() => {
      fired = true;
    }, 10);
    clock.clearTimeout(handle);
    clock.advance(100);
    expect(fired).toBe(false);
  });
});
