/**
 * The connection, as a state machine. This is the product.
 *
 * THE ORDER IS THE WHOLE DESIGN
 * -----------------------------
 * Every connection attempt asks the same question in the same order:
 *
 *   1. Is the hub reachable on this network right now?  -> **Local**
 *   2. Failing that, is the tunnel reachable?           -> **Remote**
 *   3. Failing that                                     -> **Offline**
 *
 * Never the other way round, and never sticky. A phone that connected through
 * the cloud on cellular and then walks into the house must end up on the LAN
 * link within seconds, because the alternative is a customer standing three
 * metres from their hub watching a light take most of a second to come on. So
 * while the app is on `remote` it keeps re-probing the LAN
 * ({@link ConnectionManagerOptions.localRecheckIntervalMs}), and the moment a
 * hub answers it opens the local link, *then* drops the tunnel -- in that
 * order, so there is never a gap where the controls are dead.
 *
 * OFFLINE IS A FIRST-CLASS STATE, NOT AN ERROR SCREEN
 * ---------------------------------------------------
 * Offline keeps every value the house last reported and marks all of them
 * stale, and {@link ConnectionStatus.canControl} goes false. The customer can
 * see that the tank was 62 % at 21:14 and that the geyser was off; they cannot
 * tap anything. Both halves matter. Hiding the data makes the app useless on a
 * flaky connection; leaving the buttons live makes it dishonest.
 *
 * AND NOTHING IS EVER QUEUED
 * --------------------------
 * {@link ConnectionManager.command} goes through {@link CommandGate}, which
 * discards anything it cannot send at the instant it is asked. On every link
 * loss this class calls `discardAll` *before* it schedules a reconnect, so by
 * the time any reconnect code exists there is nothing left for it to replay.
 * Read `commandGate.ts` for the failure that rule prevents.
 */

import { systemClock, type Clock, type TimerHandle } from './clock';
import { CommandGate, type CommandResult, type DiscardRecord } from './commandGate';
import {
  discoverLocalHub,
  hubCandidates,
  localEndpoint,
  type HubCandidate,
} from './discovery';
import { ControlUnavailableError } from './errors';
import { API_ROOT, readStatesMap } from './protocol';
import { HubSocket } from './socket';
import { StateStore } from './stateStore';
import {
  LOCAL_LATENCY_BUDGET_MS,
  type CachedEntityState,
  type ConnectionReason,
  type ConnectionState,
  type ConnectionStatus,
  type Endpoint,
  type EntityState,
  type FetchLike,
  type HubNotification,
  type NetworkMonitor,
  type NotificationListener,
  type StatesListener,
  type StatusListener,
  type Unsubscribe,
  type WebSocketFactory,
} from './types';

/**
 * Reconnect backoff, milliseconds.
 *
 * Much more aggressive than the hub's outbound cloud backoff, which ends at
 * fifteen minutes -- and for a good reason. The hub is retrying in a cupboard
 * with nobody watching, so patience costs nothing. The app is retrying with a
 * person holding it, and a thirty-second gap between attempts is a person who
 * has already given up and used the wall switch. It still ends at thirty
 * seconds rather than hammering, because a phone in a pocket with no WiFi
 * should not spend the evening waking the radio.
 */
export const DEFAULT_BACKOFF_MS: readonly number[] = [500, 1000, 2000, 5000, 10000, 30000];

/** How often to look for the LAN hub while connected through the tunnel. */
export const DEFAULT_LOCAL_RECHECK_MS = 20000;

/** Where the tunnel lives, and which house this app is for. */
export interface RemoteConfig {
  /** Origin of the cloud relay, e.g. `https://tunnel.veyviz.in`. */
  readonly baseUrl: string;
  /** Which site the relay should join this socket to. */
  readonly siteId: string;
}

export interface LocalConfig {
  /** The address that worked last time. Probed first, alone. */
  readonly lastKnown?: string | null;
  /** Addresses the installer pinned. */
  readonly configured?: readonly string[];
  /** DHCP/router names to try. Defaults to `veyviz.local` and `veyviz`. */
  readonly hostnames?: readonly string[];
  readonly port?: number;
  readonly probeTimeoutMs?: number;
}

export interface ConnectionManagerOptions {
  readonly webSocketFactory: WebSocketFactory;
  readonly fetchImpl: FetchLike;
  /** Site token. Presented on `hello` and as a bearer token on REST. */
  readonly token: string | null;
  /** Site name to insist on when probing. See `DiscoveryOptions.expectSite`. */
  readonly siteName?: string | null;
  readonly local: LocalConfig;
  readonly remote: RemoteConfig | null;
  readonly clock?: Clock;
  readonly network?: NetworkMonitor;
  readonly backoffMs?: readonly number[];
  readonly localRecheckIntervalMs?: number;
  readonly commandTimeoutMs?: number;
  readonly connectTimeoutMs?: number;
  readonly heartbeatIntervalMs?: number;
  readonly heartbeatTimeoutMs?: number;
  /**
   * Called when a LAN hub answers at a new address, so the app can persist it
   * and get the one-round-trip fast path next launch.
   */
  readonly onLocalHostFound?: (authority: string) => void;
}

/** REST + WS base for the tunnel. The relay mounts the hub's API verbatim. */
export function remoteEndpointFor(config: RemoteConfig): Endpoint {
  const origin = config.baseUrl.replace(/\/+$/, '');
  const authority = origin.replace(/^https?:\/\//, '');
  const base = `${origin}/site/${encodeURIComponent(config.siteId)}${API_ROOT}`;
  return {
    path: 'remote',
    authority,
    httpUrl: base,
    wsUrl: base.replace(/^http:/, 'ws:').replace(/^https:/, 'wss:'),
    site: null,
  };
}

export class ConnectionManager {
  readonly states = new StateStore();
  readonly gate: CommandGate;

  private readonly options: ConnectionManagerOptions;
  private readonly clock: Clock;
  private readonly backoff: readonly number[];

  private socket: HubSocket | null = null;
  private endpoint: Endpoint | null = null;
  private state: ConnectionState = 'offline';
  private reason: ConnectionReason = 'starting';
  private since: number;
  private lastError: string | null = null;
  private latency: number | null = null;
  private attempt = 0;
  private retryAt: number | null = null;

  private retryTimer: TimerHandle | null = null;
  private recheckTimer: TimerHandle | null = null;
  private connecting = false;
  private stopped = true;
  private networkOff: Unsubscribe | null = null;

  private readonly statusListeners = new Set<StatusListener>();
  private readonly statesListeners = new Set<StatesListener>();
  private readonly notificationListeners = new Set<NotificationListener>();

  constructor(options: ConnectionManagerOptions) {
    this.options = options;
    this.clock = options.clock ?? systemClock;
    this.backoff = options.backoffMs ?? DEFAULT_BACKOFF_MS;
    this.since = this.clock.now();
    this.gate = new CommandGate(this.clock, {
      timeoutMs: options.commandTimeoutMs ?? undefined,
    });
  }

  // ------------------------------------------------------------- lifecycle

  /** Begin connecting. Safe to call twice. */
  start(): void {
    if (!this.stopped) {
      return;
    }
    this.stopped = false;
    this.attempt = 0;
    if (this.options.network !== undefined) {
      this.networkOff = this.options.network.subscribe((info) => {
        if (this.stopped) {
          return;
        }
        if (!info.reachable) {
          this.dropLink('network-down', 'the device has no network');
          return;
        }
        // The radio just came back. Do not sit out the rest of a backoff the
        // radio's absence caused.
        this.attempt = 0;
        this.refresh();
      });
    }
    void this.attemptConnect();
  }

  /**
   * Stop, and mean it. No reconnect is scheduled after this.
   *
   * Called when the app goes to the background: a socket held open behind a
   * lock screen is a radio kept awake for a screen nobody is looking at.
   */
  stop(): void {
    this.stopped = true;
    this.cancelTimers();
    this.networkOff?.();
    this.networkOff = null;
    const socket = this.socket;
    this.socket = null;
    socket?.close('the app stopped the connection');
    this.gate.discardAll('offline', 'the app stopped the connection');
    this.setState('offline', 'stopped', null);
  }

  /** Try again now, cancelling any pending backoff. Foreground, pull-to-refresh. */
  refresh(): void {
    if (this.stopped) {
      return;
    }
    this.cancelRetry();
    void this.attemptConnect();
  }

  // -------------------------------------------------------------- observing

  status(): ConnectionStatus {
    const ready = this.socket !== null && this.socket.ready;
    return {
      state: this.state,
      since: this.since,
      endpoint: this.endpoint,
      latencyMs: this.latency,
      withinLocalBudget:
        this.state === 'local' && this.latency !== null
          ? this.latency <= LOCAL_LATENCY_BUDGET_MS
          : null,
      canControl: ready && this.state !== 'offline',
      reason: this.reason,
      lastError: this.lastError,
      attempt: this.attempt,
      retryAt: this.retryAt,
    };
  }

  onStatus(listener: StatusListener): Unsubscribe {
    this.statusListeners.add(listener);
    listener(this.status());
    return () => this.statusListeners.delete(listener);
  }

  onStates(listener: StatesListener): Unsubscribe {
    this.statesListeners.add(listener);
    return () => this.statesListeners.delete(listener);
  }

  onNotification(listener: NotificationListener): Unsubscribe {
    this.notificationListeners.add(listener);
    return () => this.notificationListeners.delete(listener);
  }

  /** One entity, or an explicit unknown. Never throws, never invents a value. */
  read(key: string): CachedEntityState {
    return this.states.read(key);
  }

  /** Discarded control attempts, for the diagnostics screen. */
  discards(): readonly DiscardRecord[] {
    return this.gate.discards();
  }

  // ---------------------------------------------------------------- control

  /**
   * Switch something. **The only control path in the app.**
   *
   * Rejects -- immediately, with nothing sent and nothing remembered -- when
   * there is no link. Rejects when the link dies before the hub answers.
   * Rejects when the hub refuses. It never resolves optimistically and it never
   * defers.
   *
   * Screens should await it and show the failure. They must not assume the
   * entity changed: the resolved {@link CommandResult} carries the state the
   * hub reports *after* the command, which is the only value that is true.
   */
  command(key: string, command: Readonly<Record<string, unknown>>): Promise<CommandResult> {
    if (this.state === 'offline' || this.socket === null || !this.socket.ready) {
      // Straight to the gate with a null link, so the attempt is recorded as a
      // discard and the customer's failure is counted rather than swallowed.
      return this.gate.send(null, key, command);
    }
    return this.gate.send(this.socket, key, command);
  }

  /** Convenience for the overwhelmingly common case: a relay or a switch. */
  setSwitch(key: string, on: boolean): Promise<CommandResult> {
    return this.command(key, { state: on });
  }

  /**
   * Ask the hub for everything again.
   *
   * Used when the app returns to the foreground on a link that stayed open: the
   * phone may have been asleep through fifty state pushes it never processed.
   */
  async resync(): Promise<void> {
    const socket = this.socket;
    if (socket === null || !socket.ready) {
      throw new ControlUnavailableError('no link to the hub');
    }
    const body = await socket.request('snapshot', {});
    this.applyStates(readStatesMap(body));
  }

  // --------------------------------------------------------------- internals

  private async attemptConnect(): Promise<void> {
    if (this.stopped || this.connecting) {
      return;
    }
    if (this.socket !== null && this.socket.ready) {
      return;
    }
    this.connecting = true;
    try {
      const info = this.options.network?.current();
      if (info !== undefined && !info.reachable) {
        this.setState('offline', 'network-down', 'the device has no network');
        this.scheduleRetry();
        return;
      }

      // ------------------------------------------------------------ 1. local
      const onWifi = info === undefined || info.wifi;
      // "No hub answered" and "the hub answered but the link would not open"
      // are two different support calls -- a router problem versus a token or
      // a hub problem -- and collapsing them into one message costs an
      // afternoon on the phone.
      let localLinkRefused = false;
      if (onWifi) {
        const found = await this.findLocalHub();
        if (this.stopped) {
          return;
        }
        if (found !== null) {
          const endpoint = localEndpoint(found);
          if (await this.openLink(endpoint, 'local-hub-found')) {
            this.options.onLocalHostFound?.(found.authority);
            return;
          }
          localLinkRefused = true;
        }
      }

      // ----------------------------------------------------------- 2. remote
      const remote = this.options.remote;
      if (remote !== null) {
        if (await this.openLink(remoteEndpointFor(remote), 'remote-connected')) {
          return;
        }
        this.setState(
          'offline',
          'no-remote-reachable',
          this.lastError ?? 'the tunnel did not answer',
        );
        this.scheduleRetry();
        return;
      }

      // ---------------------------------------------------------- 3. offline
      this.setState(
        'offline',
        onWifi ? 'no-local-hub' : 'no-remote-configured',
        localLinkRefused
          ? (this.lastError ?? 'the hub was found but the link would not open')
          : onWifi
            ? 'no hub answered on this network'
            : 'no cloud tunnel is configured',
      );
      this.scheduleRetry();
    } finally {
      this.connecting = false;
    }
  }

  private async findLocalHub() {
    const local = this.options.local;
    const candidates: HubCandidate[] = hubCandidates({
      lastKnown: local.lastKnown ?? null,
      configured: local.configured ?? [],
      hostnames: local.hostnames,
      port: local.port,
    });
    return discoverLocalHub({
      candidates,
      clock: this.clock,
      fetchImpl: this.options.fetchImpl,
      token: this.options.token,
      timeoutMs: local.probeTimeoutMs,
      expectSite: this.options.siteName ?? null,
    });
  }

  /** Open a link to `endpoint`. Returns whether it came up. */
  private async openLink(endpoint: Endpoint, reason: ConnectionReason): Promise<boolean> {
    // The socket's own close callback needs to know which socket it belongs to,
    // and it can fire during the handshake -- before `HubSocket.open` has
    // returned anything to hold. The holder is filled in only once the link is
    // genuinely ours, so a handshake that dies on the way up cannot be mistaken
    // for the *current* link going down and tear a good one out from under it.
    const holder: { socket: HubSocket | null } = { socket: null };
    let opened: { socket: HubSocket; states: Map<string, EntityState> };
    try {
      opened = await HubSocket.open({
        url: endpoint.wsUrl,
        token: this.options.token,
        clock: this.clock,
        webSocketFactory: this.options.webSocketFactory,
        connectTimeoutMs: this.options.connectTimeoutMs,
        requestTimeoutMs: this.options.commandTimeoutMs,
        heartbeatIntervalMs: this.options.heartbeatIntervalMs,
        heartbeatTimeoutMs: this.options.heartbeatTimeoutMs,
        onState: (key, state) => this.applyStates(new Map([[key, state]])),
        onNotification: (notification) => this.emitNotification(notification),
        onLatency: (ms) => this.onLatency(ms),
        onClose: (detail) => this.onSocketClosed(holder.socket, detail),
      });
    } catch (error) {
      this.lastError = error instanceof Error ? error.message : String(error);
      return false;
    }
    if (this.stopped) {
      opened.socket.close('the app stopped while connecting');
      return false;
    }

    // Order matters: the new link is live before the old one is dropped, so
    // promoting from the tunnel to the LAN never leaves a window where a tap
    // would be discarded.
    const previous = this.socket;
    holder.socket = opened.socket;
    this.socket = opened.socket;
    this.endpoint = { ...endpoint, site: opened.socket.siteName ?? endpoint.site ?? null };
    this.attempt = 0;
    this.lastError = null;
    this.latency = null;
    this.states.markFresh();
    this.applyStates(opened.states);
    previous?.close('replaced by a better link');
    this.setState(endpoint.path, reason, null);
    this.scheduleLocalRecheck();
    return true;
  }

  private onSocketClosed(socket: HubSocket | null, detail: string): void {
    if (socket === null || this.socket !== socket) {
      // Either a handshake that never became the current link, or a link we
      // already replaced closing on its way out. Neither is an event.
      return;
    }
    this.socket = null;
    this.dropLink(
      detail.includes('heartbeat') ? 'heartbeat-timeout' : 'link-lost',
      detail,
    );
  }

  /**
   * Everything that happens when a link goes, in the order it has to happen.
   *
   * The discard comes *first*, before the state change and long before any
   * reconnect is scheduled. That ordering is the enforcement: a reconnect
   * cannot replay what has already been rejected and forgotten.
   */
  private dropLink(reason: ConnectionReason, detail: string): void {
    const socket = this.socket;
    this.socket = null;
    socket?.close(detail);

    this.gate.discardAll('link-lost', detail);

    const stale = this.states.markStale();
    if (stale.size > 0) {
      this.emitStates(stale);
    }
    this.latency = null;
    this.setState('offline', reason, detail);
    this.cancelRecheck();
    if (!this.stopped) {
      this.scheduleRetry();
    }
  }

  private onLatency(roundTripMs: number): void {
    this.latency = roundTripMs;
    this.emitStatus();
  }

  private setState(
    state: ConnectionState,
    reason: ConnectionReason,
    error: string | null,
  ): void {
    const changed = state !== this.state || reason !== this.reason;
    if (state !== this.state) {
      this.since = this.clock.now();
    }
    this.state = state;
    this.reason = reason;
    if (error !== null) {
      this.lastError = error;
    }
    if (state !== 'offline') {
      this.retryAt = null;
    }
    if (changed || error !== null) {
      this.emitStatus();
    }
  }

  private scheduleRetry(): void {
    if (this.stopped || this.retryTimer !== null) {
      return;
    }
    const index = Math.min(this.attempt, this.backoff.length - 1);
    const delay = this.backoff[index] ?? 30000;
    this.attempt += 1;
    this.retryAt = this.clock.now() + delay;
    this.retryTimer = this.clock.setTimeout(() => {
      this.retryTimer = null;
      this.retryAt = null;
      void this.attemptConnect();
    }, delay);
    this.emitStatus();
  }

  /**
   * While on the tunnel, keep asking whether the LAN has appeared.
   *
   * This is the mechanism that makes "local is the default and the cloud is the
   * fallback" true over time rather than only at launch. It runs only on
   * `remote`: on `local` there is nothing better to find.
   */
  private scheduleLocalRecheck(): void {
    this.cancelRecheck();
    if (this.state !== 'remote' && this.endpoint?.path !== 'remote') {
      return;
    }
    const interval = this.options.localRecheckIntervalMs ?? DEFAULT_LOCAL_RECHECK_MS;
    if (interval <= 0) {
      return;
    }
    this.recheckTimer = this.clock.setTimeout(() => {
      this.recheckTimer = null;
      void this.tryPromoteToLocal();
    }, interval);
  }

  private async tryPromoteToLocal(): Promise<void> {
    if (this.stopped || this.state !== 'remote' || this.connecting) {
      return;
    }
    const info = this.options.network?.current();
    if (info !== undefined && !info.wifi) {
      this.scheduleLocalRecheck();
      return;
    }
    this.connecting = true;
    try {
      const found = await this.findLocalHub();
      if (found === null || this.stopped || this.state !== 'remote') {
        return;
      }
      const promoted = await this.openLink(localEndpoint(found), 'promoted-to-local');
      if (promoted) {
        this.options.onLocalHostFound?.(found.authority);
      }
    } finally {
      this.connecting = false;
      if (this.state === 'remote') {
        this.scheduleLocalRecheck();
      }
    }
  }

  private cancelRetry(): void {
    if (this.retryTimer !== null) {
      this.clock.clearTimeout(this.retryTimer);
      this.retryTimer = null;
      this.retryAt = null;
    }
  }

  private cancelRecheck(): void {
    if (this.recheckTimer !== null) {
      this.clock.clearTimeout(this.recheckTimer);
      this.recheckTimer = null;
    }
  }

  private cancelTimers(): void {
    this.cancelRetry();
    this.cancelRecheck();
  }

  private applyStates(states: ReadonlyMap<string, EntityState>): void {
    const at = this.clock.now();
    const changed = new Map<string, CachedEntityState>();
    for (const [key, state] of states) {
      const next = this.states.apply(key, state, at);
      if (next !== null) {
        changed.set(key, next);
      }
    }
    if (changed.size > 0) {
      this.emitStates(changed);
    }
  }

  private emitStates(changed: ReadonlyMap<string, CachedEntityState>): void {
    const all = this.states.all();
    for (const listener of [...this.statesListeners]) {
      listener(changed, all);
    }
  }

  private emitStatus(): void {
    const status = this.status();
    for (const listener of [...this.statusListeners]) {
      listener(status);
    }
  }

  private emitNotification(notification: HubNotification): void {
    for (const listener of [...this.notificationListeners]) {
      listener(notification);
    }
  }
}
