/**
 * Test doubles: a WebSocket that is not a socket, and a hub that is not a hub.
 *
 * {@link FakeHub} speaks the *real* wire protocol -- the one in
 * `hub/veyviz_agent/api.py::ApiModule._handle_op` -- rather than a convenient
 * approximation of it. `hello` wants the token, `subscribe` answers with a
 * `states` map, `command` answers 503-shaped when the device is down, replies
 * echo the `id`, and pushes carry no `id`. A fake that were friendlier than the
 * hub would let the app ship a bug the hub then produces on a customer's phone.
 *
 * Everything is driven by microtasks rather than real timers, so a test settles
 * with `await settle()` and never waits on a wall clock.
 */

import {
  WS_CLOSED,
  WS_CONNECTING,
  WS_OPEN,
  type EntityState,
  type FetchLike,
  type FetchResponseLike,
  type NetworkInfo,
  type NetworkMonitor,
  type Unsubscribe,
  type WebSocketFactory,
  type WebSocketLike,
} from '../../src/connection/types';
import { flushMicrotasks } from '../../src/connection/clock';

/** Let every queued microtask run. Enough rounds to settle a full handshake. */
export function settle(rounds = 60): Promise<void> {
  return flushMicrotasks(rounds);
}

// ------------------------------------------------------------------ sockets

export class FakeWebSocket implements WebSocketLike {
  readyState = WS_CONNECTING;
  readonly url: string;
  /** Raw text frames the app wrote, in order. */
  readonly sent: string[] = [];
  closedWith: string | null = null;

  onopen: ((event?: unknown) => void) | null = null;
  onclose: ((event?: { code?: number; reason?: string }) => void) | null = null;
  onerror: ((event?: unknown) => void) | null = null;
  onmessage: ((event: { data: unknown }) => void) | null = null;

  /** Called with each decoded frame the app sent. Set by {@link FakeHub}. */
  onClientFrame: ((frame: Record<string, unknown>) => void) | null = null;

  constructor(url: string) {
    this.url = url;
  }

  /** Every JSON frame the app sent, decoded. */
  frames(): Record<string, unknown>[] {
    return this.sent.map((text) => JSON.parse(text) as Record<string, unknown>);
  }

  /** Frames of one op. The assertion most tests actually want. */
  framesOfOp(op: string): Record<string, unknown>[] {
    return this.frames().filter((frame) => frame['op'] === op);
  }

  send(data: string): void {
    if (this.readyState !== WS_OPEN) {
      throw new Error('send on a socket that is not open');
    }
    this.sent.push(data);
    const frame = JSON.parse(data) as Record<string, unknown>;
    queueMicrotask(() => {
      // A frame written onto a link that dies before it is delivered is lost in
      // flight -- which is exactly the case the no-queue rule is about, so the
      // fake has to model it rather than deliver it anyway.
      if (this.readyState !== WS_OPEN) {
        return;
      }
      this.onClientFrame?.(frame);
    });
  }

  close(_code?: number, reason?: string): void {
    if (this.readyState === WS_CLOSED) {
      return;
    }
    this.readyState = WS_CLOSED;
    this.closedWith = reason ?? 'closed by the app';
  }

  // --------------------------------------------------------- test controls

  /** Complete the connect. Deferred one microtask so handlers are attached. */
  acceptConnection(): void {
    queueMicrotask(() => {
      if (this.readyState !== WS_CONNECTING) {
        return;
      }
      this.readyState = WS_OPEN;
      this.onopen?.();
    });
  }

  /** Deliver one server frame to the app. */
  deliver(payload: Record<string, unknown>): void {
    queueMicrotask(() => {
      if (this.readyState !== WS_OPEN) {
        return;
      }
      this.onmessage?.({ data: JSON.stringify(payload) });
    });
  }

  /** The far end went away: WiFi dropped, hub rebooted, tunnel collapsed. */
  serverClose(reason = 'the hub closed the link'): void {
    if (this.readyState === WS_CLOSED) {
      return;
    }
    this.readyState = WS_CLOSED;
    this.closedWith = reason;
    this.onclose?.({ code: 1006, reason });
  }
}

// --------------------------------------------------------------------- hub

export interface FakeHubOptions {
  site?: string;
  token?: string | null;
  states?: Record<string, EntityState>;
  /** Devices that are "not connected", so `command` answers like the hub does. */
  offlineDevices?: readonly string[];
  /** Refuse the handshake, whatever token is offered. */
  refuseHello?: boolean;
  /** Never complete the TCP connect, so the connect timeout has to fire. */
  refuseConnection?: boolean;
  /** Stop answering heartbeats: a link that is dead but still looks open. */
  ignorePing?: boolean;
}

export interface CommandRecord {
  readonly key: string;
  readonly command: Readonly<Record<string, unknown>>;
}

export class FakeHub {
  readonly site: string;
  readonly token: string | null;
  readonly states = new Map<string, EntityState>();
  readonly sockets: FakeWebSocket[] = [];
  /** Every command the hub actually received. The replay detector. */
  readonly commands: CommandRecord[] = [];
  offlineDevices: Set<string>;
  refuseHello: boolean;
  refuseConnection: boolean;
  ignorePing: boolean;

  private subscribed = new Set<FakeWebSocket>();

  constructor(options: FakeHubOptions = {}) {
    this.site = options.site ?? 'valiyaveedu';
    this.token = options.token ?? null;
    this.offlineDevices = new Set(options.offlineDevices ?? []);
    this.refuseHello = options.refuseHello ?? false;
    this.refuseConnection = options.refuseConnection ?? false;
    this.ignorePing = options.ignorePing ?? false;
    for (const [key, state] of Object.entries(options.states ?? {})) {
      this.states.set(key, state);
    }
  }

  /** The factory to hand {@link ConnectionManager}. */
  factory(): WebSocketFactory {
    return (url: string) => {
      const socket = new FakeWebSocket(url);
      this.sockets.push(socket);
      socket.onClientFrame = (frame) => this.handle(socket, frame);
      if (!this.refuseConnection) {
        socket.acceptConnection();
      }
      return socket;
    };
  }

  /** The socket the app is currently using, if any. */
  currentSocket(): FakeWebSocket | undefined {
    return [...this.sockets].reverse().find((socket) => socket.readyState === WS_OPEN);
  }

  /** Push a state change, as the hub's `on_state` fan-out does. */
  push(key: string, state: EntityState): void {
    this.states.set(key, state);
    for (const socket of this.subscribed) {
      if (socket.readyState === WS_OPEN) {
        socket.deliver({ op: 'state', key, ...state });
      }
    }
  }

  /** Push a notification. */
  notify(payload: Record<string, unknown>): void {
    for (const socket of this.subscribed) {
      if (socket.readyState === WS_OPEN) {
        socket.deliver({ op: 'notification', ...payload });
      }
    }
  }

  /** Kill every live link. WiFi off, hub rebooted, tunnel down. */
  dropAll(reason = 'the link dropped'): void {
    for (const socket of this.sockets) {
      if (socket.readyState === WS_OPEN) {
        socket.serverClose(reason);
      }
    }
    this.subscribed.clear();
  }

  /** Commands received for one entity. */
  commandsFor(key: string): CommandRecord[] {
    return this.commands.filter((record) => record.key === key);
  }

  private handle(socket: FakeWebSocket, frame: Record<string, unknown>): void {
    const id = frame['id'];
    const op = String(frame['op'] ?? '');
    const reply = (body: Record<string, unknown>): void => {
      socket.deliver(id === undefined ? body : { ...body, id });
    };

    switch (op) {
      case 'hello': {
        const offered = frame['token'];
        const authorised =
          !this.refuseHello && (this.token === null || offered === this.token);
        reply(
          authorised
            ? { ok: true, op: 'hello', site: this.site }
            : { ok: false, op: 'hello', error: 'unauthorised' },
        );
        return;
      }
      case 'ping':
        if (this.ignorePing) {
          return;
        }
        reply({ ok: true, op: 'pong' });
        return;
      case 'subscribe':
        this.subscribed.add(socket);
        reply({ ok: true, op: 'subscribe', states: this.statesBody() });
        return;
      case 'unsubscribe':
        this.subscribed.delete(socket);
        reply({ ok: true, op: 'unsubscribe' });
        return;
      case 'snapshot':
        reply({ ok: true, op: 'snapshot', states: this.statesBody() });
        return;
      case 'state': {
        const key = String(frame['key'] ?? '');
        const state = this.states.get(key) ?? { value: null, available: false };
        reply({ ok: true, op: 'state', key, ...state });
        return;
      }
      case 'command': {
        const key = String(frame['key'] ?? '');
        const command: Record<string, unknown> = {};
        for (const [name, value] of Object.entries(frame)) {
          if (name !== 'op' && name !== 'id' && name !== 'key' && name !== 'token') {
            command[name] = value;
          }
        }
        const device = key.split('.')[0] ?? '';
        if (this.offlineDevices.has(device)) {
          // Exactly the hub's answer, comment and all: not queued, on purpose.
          reply({ ok: false, op: 'command', error: `${device} is not connected`, key });
          return;
        }
        if (!this.states.has(key)) {
          reply({ ok: false, op: 'command', error: `no entity '${key}' on this site`, key });
          return;
        }
        this.commands.push({ key, command });
        const next: EntityState =
          'state' in command
            ? { value: command['state'] as boolean, available: true }
            : (this.states.get(key) as EntityState);
        this.states.set(key, next);
        reply({ ok: true, op: 'command', key, ...next });
        // The hub also fans the change out to every subscriber.
        for (const other of this.subscribed) {
          if (other.readyState === WS_OPEN) {
            other.deliver({ op: 'state', key, ...next });
          }
        }
        return;
      }
      default:
        reply({ ok: false, error: `unknown op '${op}'` });
    }
  }

  private statesBody(): Record<string, EntityState> {
    const out: Record<string, EntityState> = {};
    for (const [key, state] of this.states) {
      out[key] = state;
    }
    return out;
  }
}

// ------------------------------------------------------------------- fetch

export type FetchRoute =
  | { kind: 'json'; status: number; body: unknown }
  | { kind: 'refuse'; message: string }
  | { kind: 'blackhole' };

export interface FakeFetchOptions {
  /** Exact-URL routes, checked first. */
  routes?: Record<string, FetchRoute>;
  /** Authorities that answer `/health` as a healthy hub. */
  hubs?: Record<string, { site: string; devicesTotal?: number; devicesConnected?: number }>;
  /** Everything unmatched. Defaults to a refused connection. */
  fallback?: FetchRoute;
}

export interface FakeFetch {
  readonly impl: FetchLike;
  /** Every URL requested, in order. */
  readonly urls: string[];
  routes: Record<string, FetchRoute>;
  hubs: Record<string, { site: string; devicesTotal?: number; devicesConnected?: number }>;
}

function jsonResponse(status: number, body: unknown): FetchResponseLike {
  return {
    ok: status >= 200 && status < 300,
    status,
    text: () => Promise.resolve(JSON.stringify(body)),
  };
}

/**
 * A `fetch` that never touches a network.
 *
 * The default for an unknown address is a *refused connection* rather than a
 * hang, because that is what a LAN address with nothing listening on it
 * actually does, and it keeps a discovery test to microtasks. Use
 * `{kind:'blackhole'}` for the address that has to make the probe timeout fire.
 */
export function fakeFetch(options: FakeFetchOptions = {}): FakeFetch {
  const state: FakeFetch = {
    urls: [],
    routes: { ...(options.routes ?? {}) },
    hubs: { ...(options.hubs ?? {}) },
    impl: (url) => {
      state.urls.push(url);
      const route = state.routes[url];
      if (route !== undefined) {
        return resolveRoute(route);
      }
      const health = matchHealth(url, state.hubs);
      if (health !== null) {
        return Promise.resolve(jsonResponse(200, health));
      }
      return resolveRoute(
        options.fallback ?? { kind: 'refuse', message: 'connection refused' },
      );
    },
  };
  return state;
}

function resolveRoute(route: FetchRoute): Promise<FetchResponseLike> {
  switch (route.kind) {
    case 'json':
      return Promise.resolve(jsonResponse(route.status, route.body));
    case 'refuse':
      return Promise.reject(new Error(route.message));
    case 'blackhole':
      return new Promise<FetchResponseLike>(() => undefined);
  }
}

function matchHealth(
  url: string,
  hubs: Record<string, { site: string; devicesTotal?: number; devicesConnected?: number }>,
): Record<string, unknown> | null {
  for (const [authority, hub] of Object.entries(hubs)) {
    if (url === `http://${authority}/api/v1/health`) {
      return {
        ok: true,
        status: 'ok',
        site: hub.site,
        at: '2026-04-12T21:14:00+05:30',
        devices_total: hub.devicesTotal ?? 4,
        devices_connected: hub.devicesConnected ?? 4,
        provisioned: true,
      };
    }
  }
  return null;
}

// ----------------------------------------------------------------- network

export class FakeNetwork implements NetworkMonitor {
  private info: NetworkInfo;
  private readonly listeners = new Set<(info: NetworkInfo) => void>();

  constructor(info: NetworkInfo = { reachable: true, wifi: true }) {
    this.info = info;
  }

  current(): NetworkInfo {
    return this.info;
  }

  subscribe(listener: (info: NetworkInfo) => void): Unsubscribe {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  set(info: NetworkInfo): void {
    this.info = info;
    for (const listener of [...this.listeners]) {
      listener(info);
    }
  }
}

/** A live entity reading, for readability at call sites. */
export function on(): EntityState {
  return { value: true, available: true };
}

export function off(): EntityState {
  return { value: false, available: true };
}

export function unavailable(): EntityState {
  return { value: null, available: false };
}

export function reading(value: number): EntityState {
  return { value, available: true };
}
