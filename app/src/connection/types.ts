/**
 * The vocabulary the rest of the app codes against.
 *
 * Two ideas carry most of the weight here and both are deliberately narrow:
 *
 * 1. {@link ConnectionState} has exactly three values and no fourth. There is
 *    no `connecting`, no `degraded`, no `reconnecting`. A person looking at the
 *    indicator is asking one question -- "can I switch things, and is it going
 *    to be fast?" -- and every additional state is a state they have to learn
 *    the meaning of. `connecting` in particular is a trap: while the app is
 *    connecting, controls must behave exactly as they do when offline, so
 *    giving it its own state invites a screen to enable a button during it.
 *
 * 2. {@link EntityState} always states its availability. It mirrors
 *    `encode_state()` in `hub/veyviz_agent/api.py`, which mirrors rule 3 in
 *    `docs/architecture.md`: an unknown reading is not a number, and a screen
 *    that renders `value: null` as `0` or as "off" is the bug that rule exists
 *    to prevent.
 */

/** Where the indicator sits. Exactly three, forever. */
export type ConnectionState = 'local' | 'remote' | 'offline';

/** Which physical route the socket took. Never a state on its own. */
export type ConnectionPath = 'local' | 'remote';

/**
 * Round-trip budget for the local path, in milliseconds.
 *
 * A tap on a bedroom light that takes most of a second sends the customer back
 * to the wall switch, and they do not come back. On the LAN the whole path is
 * one WebSocket frame, a dictionary lookup on the hub and an ESPHome native API
 * write, which is comfortably inside this. Exceeding it on `local` is reported
 * (see {@link ConnectionStatus.withinLocalBudget}) rather than hidden, because
 * a "local" connection that behaves like a cloud one is a support call whose
 * first question is which path was in use.
 */
export const LOCAL_LATENCY_BUDGET_MS = 100;

/** One entity reading, with availability stated rather than implied. */
export interface EntityState {
  /** JSON value, or `null` when the hub could not measure it. */
  readonly value: string | number | boolean | null;
  /** `false` means unknown. It does *not* mean off, and it is not zero. */
  readonly available: boolean;
}

/** An entity reading plus how the app came by it. */
export interface CachedEntityState extends EntityState {
  /** Clock reading when this value arrived. */
  readonly at: number;
  /**
   * True when the link that produced this value is gone. The value is the last
   * thing the house actually said; it is not what the house is saying now.
   */
  readonly stale: boolean;
}

/** A hub the app can talk to, and how to reach it. */
export interface Endpoint {
  readonly path: ConnectionPath;
  /** `host` or `host:port`, exactly as it goes into a URL authority. */
  readonly authority: string;
  /** Base for REST, including the `/api/v1` root. */
  readonly httpUrl: string;
  /** WebSocket URL. `ws://` on the LAN, `wss://` through the tunnel. */
  readonly wsUrl: string;
  /** Site name the endpoint reported, when it has been probed. */
  readonly site?: string | null;
}

/** Why the connection is where it is. Shown in diagnostics, not on the tile. */
export type ConnectionReason =
  | 'starting'
  | 'local-hub-found'
  | 'no-local-hub'
  | 'remote-connected'
  | 'no-remote-configured'
  | 'no-remote-reachable'
  | 'link-lost'
  | 'handshake-refused'
  | 'heartbeat-timeout'
  | 'network-down'
  | 'stopped'
  | 'promoted-to-local';

/** Everything the indicator and the diagnostics page need, in one object. */
export interface ConnectionStatus {
  readonly state: ConnectionState;
  /** Clock reading at which the app entered {@link state}. */
  readonly since: number;
  readonly endpoint: Endpoint | null;
  /** Last measured heartbeat round trip, or `null` before the first one. */
  readonly latencyMs: number | null;
  /**
   * `true` only on `local` with a measured round trip inside
   * {@link LOCAL_LATENCY_BUDGET_MS}. `null` when there is nothing measured yet.
   */
  readonly withinLocalBudget: boolean | null;
  /**
   * **The one flag a control widget reads.** False whenever a command sent now
   * could not be delivered now.
   */
  readonly canControl: boolean;
  readonly reason: ConnectionReason;
  readonly lastError: string | null;
  /** How many reconnects have been attempted since the last good link. */
  readonly attempt: number;
  /** Clock reading of the next reconnect attempt, when one is scheduled. */
  readonly retryAt: number | null;
}

export type StatusListener = (status: ConnectionStatus) => void;

/** A batch of entity updates. Batched because the hub fans out per entity. */
export type StatesListener = (
  changed: ReadonlyMap<string, CachedEntityState>,
  all: ReadonlyMap<string, CachedEntityState>,
) => void;

/** A hub notification (`{"op":"notification", ...}`) pushed over the link. */
export interface HubNotification {
  readonly kind?: string;
  readonly message?: string;
  readonly severity?: string;
  readonly at?: string;
  readonly [field: string]: unknown;
}

export type NotificationListener = (notification: HubNotification) => void;

export type Unsubscribe = () => void;

// ------------------------------------------------------------------ transport

/**
 * The subset of `WebSocket` this layer uses.
 *
 * React Native's global `WebSocket` satisfies it, and so does a fifty-line fake
 * in a test file. Nothing in `src/connection` imports `react-native`, which is
 * exactly why `npx jest` needs no emulator.
 */
export interface WebSocketLike {
  readyState: number;
  send(data: string): void;
  close(code?: number, reason?: string): void;
  onopen: ((event?: unknown) => void) | null;
  onclose: ((event?: { code?: number; reason?: string }) => void) | null;
  onerror: ((event?: unknown) => void) | null;
  onmessage: ((event: { data: unknown }) => void) | null;
}

export const WS_CONNECTING = 0;
export const WS_OPEN = 1;
export const WS_CLOSING = 2;
export const WS_CLOSED = 3;

export type WebSocketFactory = (url: string) => WebSocketLike;

/** The subset of `fetch` this layer uses. */
export interface FetchResponseLike {
  readonly ok: boolean;
  readonly status: number;
  text(): Promise<string>;
}

export interface FetchRequestInit {
  method?: string;
  headers?: Record<string, string>;
  body?: string;
  signal?: unknown;
}

export type FetchLike = (
  url: string,
  init?: FetchRequestInit,
) => Promise<FetchResponseLike>;

/**
 * What the OS says about the radio.
 *
 * Optional. The connection layer works without it -- it just discovers, fails
 * and backs off. With it, the app can stop probing a LAN it is not on, and can
 * re-probe the instant WiFi comes back rather than waiting out a backoff.
 */
export interface NetworkMonitor {
  /** Register for changes. Returns the unsubscribe. */
  subscribe(listener: (info: NetworkInfo) => void): Unsubscribe;
  current(): NetworkInfo;
}

export interface NetworkInfo {
  /** Any network at all. */
  readonly reachable: boolean;
  /**
   * On WiFi, so a hub on the same subnet is plausible. On cellular this is
   * false and discovery is skipped: probing 192.168.x.x over LTE finds nothing
   * and costs the customer a second of staring at a spinner.
   */
  readonly wifi: boolean;
}
