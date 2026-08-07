/**
 * One WebSocket to one hub, with the handshake and the correlation on top.
 *
 * The socket knows nothing about local versus remote. It is handed a URL and a
 * token and it either becomes a working link or it fails; `manager.ts` decides
 * which URL that was and what it means. Keeping that decision out of here is
 * what lets the same class carry a LAN link and a tunnel link, which in turn is
 * what makes "the same API through the cloud" true rather than aspirational --
 * there is one implementation, so the two paths cannot drift.
 *
 * Three things this class refuses to do:
 *
 * * **It does not retry.** A request whose socket dies rejects. A request that
 *   times out rejects. Nothing is resent, ever, at this layer or above it.
 * * **It does not survive its own failure.** A heartbeat that goes unanswered
 *   closes the socket rather than hoping. A link the app believes in but which
 *   is actually dead is worse than no link: it leaves the indicator on `Local`
 *   and the controls enabled, and every tap vanishes silently.
 * * **It does not correlate on anything but `id`.** See `protocol.ts`.
 */

import type { Clock, TimerHandle } from './clock';
import {
  CommandTimeoutError,
  ConnectionError,
  HubRejectedError,
  LinkLostError,
} from './errors';
import type { GateLink } from './commandGate';
import {
  decodeServerMessage,
  encodeClientMessage,
  readStatesMap,
  type ClientOp,
} from './protocol';
import {
  WS_OPEN,
  type EntityState,
  type HubNotification,
  type WebSocketFactory,
  type WebSocketLike,
} from './types';

export const DEFAULT_CONNECT_TIMEOUT_MS = 4000;
export const DEFAULT_REQUEST_TIMEOUT_MS = 4000;
export const DEFAULT_HEARTBEAT_INTERVAL_MS = 15000;
export const DEFAULT_HEARTBEAT_TIMEOUT_MS = 5000;

export interface HubSocketOptions {
  url: string;
  token: string | null;
  clock: Clock;
  webSocketFactory: WebSocketFactory;
  connectTimeoutMs?: number;
  requestTimeoutMs?: number;
  heartbeatIntervalMs?: number;
  heartbeatTimeoutMs?: number;
  /** An unsolicited state push arrived. */
  onState?: (key: string, state: EntityState) => void;
  /** An unsolicited notification arrived. */
  onNotification?: (notification: HubNotification) => void;
  /** The link is gone. Fired exactly once per socket, whatever killed it. */
  onClose?: (reason: string) => void;
  /** A heartbeat round trip completed. */
  onLatency?: (roundTripMs: number) => void;
}

interface PendingRequest {
  readonly id: number;
  readonly timer: TimerHandle;
  resolve(body: Record<string, unknown>): void;
  reject(error: ConnectionError): void;
}

export class HubSocket implements GateLink {
  readonly url: string;
  /** Site name the hub gave in its `hello` reply. */
  siteName: string | null = null;
  /** Last heartbeat round trip, milliseconds. */
  latencyMs: number | null = null;

  private readonly clock: Clock;
  private readonly options: HubSocketOptions;
  private readonly socket: WebSocketLike;
  private readonly pending = new Map<number, PendingRequest>();
  private nextId = 1;
  private opened = false;
  private closed = false;
  private closeReason: string | null = null;
  private heartbeatTimer: TimerHandle | null = null;

  private constructor(options: HubSocketOptions) {
    this.options = options;
    this.clock = options.clock;
    this.url = options.url;
    this.socket = options.webSocketFactory(options.url);
    this.attachHandlers();
  }

  /**
   * Connect, authenticate and subscribe. Resolves only when all three are done.
   *
   * Subscribing is part of *opening* rather than a later step because a link
   * the app has not subscribed on is a link that shows nothing: the indicator
   * would say `Local` over a screen of stale values. The two facts -- "we are
   * connected" and "what we show is live" -- are made to arrive together.
   */
  static async open(options: HubSocketOptions): Promise<{
    socket: HubSocket;
    states: Map<string, EntityState>;
  }> {
    const socket = new HubSocket(options);
    try {
      await socket.awaitOpen(options.connectTimeoutMs ?? DEFAULT_CONNECT_TIMEOUT_MS);
      const hello = await socket.request('hello', { token: options.token });
      if (hello['ok'] !== true) {
        throw new HubRejectedError(
          'unauthorised',
          401,
          String(hello['error'] ?? 'the hub refused the handshake'),
        );
      }
      socket.siteName = typeof hello['site'] === 'string' ? (hello['site'] as string) : null;

      const subscribed = await socket.request('subscribe', {});
      if (subscribed['ok'] !== true) {
        throw new HubRejectedError(
          'rejected',
          400,
          String(subscribed['error'] ?? 'the hub refused the subscription'),
        );
      }
      socket.startHeartbeat();
      return { socket, states: readStatesMap(subscribed) };
    } catch (error) {
      socket.close(error instanceof Error ? error.message : 'handshake failed');
      throw error;
    }
  }

  /** True only when a frame written right now goes onto an open socket. */
  get ready(): boolean {
    return this.opened && !this.closed && this.socket.readyState === WS_OPEN;
  }

  get isClosed(): boolean {
    return this.closed;
  }

  /** In-flight requests. Goes to zero on close, and stays there. */
  get inFlight(): number {
    return this.pending.size;
  }

  /**
   * Send one op and wait for the hub's reply.
   *
   * Rejects on timeout and on close. Never resends: a control frame the hub may
   * or may not have seen must not be sent twice, because "switch the light" is
   * not idempotent from the customer's point of view even when it is idempotent
   * on the wire -- they see it flick.
   */
  request(
    op: ClientOp,
    fields: Record<string, unknown> = {},
    timeoutMs?: number,
  ): Promise<Record<string, unknown>> {
    if (this.closed) {
      return Promise.reject(new LinkLostError(this.closeReason ?? 'the link is closed'));
    }
    if (op !== 'hello' && !this.ready) {
      return Promise.reject(new LinkLostError('the socket is not open'));
    }
    if (op === 'hello' && this.socket.readyState !== WS_OPEN) {
      return Promise.reject(new LinkLostError('the socket is not open'));
    }

    const id = this.nextId++;
    const deadline = timeoutMs ?? this.options.requestTimeoutMs ?? DEFAULT_REQUEST_TIMEOUT_MS;

    return new Promise<Record<string, unknown>>((resolve, reject) => {
      const timer = this.clock.setTimeout(() => {
        this.pending.delete(id);
        reject(new CommandTimeoutError(deadline));
      }, deadline);
      this.pending.set(id, { id, timer, resolve, reject });

      try {
        this.socket.send(encodeClientMessage({ id, op, ...fields }));
      } catch (error) {
        this.clock.clearTimeout(timer);
        this.pending.delete(id);
        reject(
          new LinkLostError(error instanceof Error ? error.message : 'the write failed'),
        );
      }
    });
  }

  /**
   * Close the link and fail everything on it.
   *
   * Idempotent, and it never throws: this runs on the unhappy path, often from
   * inside a socket callback, and a throw here would strand the manager in a
   * state with no link and no reconnect scheduled.
   */
  close(reason = 'closed'): void {
    if (this.closed) {
      return;
    }
    this.closed = true;
    this.closeReason = reason;
    this.stopHeartbeat();

    const outstanding = [...this.pending.values()];
    this.pending.clear();
    for (const request of outstanding) {
      this.clock.clearTimeout(request.timer);
      request.reject(new LinkLostError(reason));
    }

    this.socket.onopen = null;
    this.socket.onmessage = null;
    this.socket.onerror = null;
    this.socket.onclose = null;
    try {
      this.socket.close();
    } catch {
      // A socket that is already gone is not an error on the way down.
    }
    this.options.onClose?.(reason);
  }

  // ------------------------------------------------------------- internals

  private attachHandlers(): void {
    this.socket.onmessage = (event) => this.onFrame(event.data);
    this.socket.onerror = () => {
      // `onerror` is advisory: browsers and React Native both follow it with an
      // `onclose`. Recording the reason here makes the close message useful.
      if (this.closeReason === null) {
        this.closeReason = 'socket error';
      }
    };
    this.socket.onclose = (event) => {
      const detail =
        event?.reason && event.reason.length > 0
          ? event.reason
          : (this.closeReason ?? 'the hub closed the link');
      this.close(detail);
    };
  }

  private awaitOpen(timeoutMs: number): Promise<void> {
    if (this.socket.readyState === WS_OPEN) {
      this.opened = true;
      return Promise.resolve();
    }
    return new Promise<void>((resolve, reject) => {
      let settled = false;
      const timer = this.clock.setTimeout(() => {
        if (settled) {
          return;
        }
        settled = true;
        reject(new CommandTimeoutError(timeoutMs));
      }, timeoutMs);

      this.socket.onopen = () => {
        if (settled) {
          return;
        }
        settled = true;
        this.clock.clearTimeout(timer);
        this.opened = true;
        resolve();
      };

      const priorClose = this.socket.onclose;
      this.socket.onclose = (event) => {
        if (!settled) {
          settled = true;
          this.clock.clearTimeout(timer);
          reject(new LinkLostError(event?.reason || 'the socket closed during connect'));
        }
        priorClose?.(event);
      };
    });
  }

  private onFrame(data: unknown): void {
    if (typeof data !== 'string') {
      return;
    }
    const message = decodeServerMessage(data);
    switch (message.kind) {
      case 'reply': {
        const request = this.pending.get(message.id);
        if (request === undefined) {
          // A reply to something that already timed out. Dropped on purpose:
          // resolving it would hand a screen the answer to a question it has
          // already been told failed.
          return;
        }
        this.pending.delete(message.id);
        this.clock.clearTimeout(request.timer);
        request.resolve(message.body as Record<string, unknown>);
        return;
      }
      case 'state':
        this.options.onState?.(message.key, message.state);
        return;
      case 'notification':
        this.options.onNotification?.(message.notification);
        return;
      case 'unknown':
        // A hub one version ahead. Ignored, not fatal.
        return;
    }
  }

  private startHeartbeat(): void {
    const interval = this.options.heartbeatIntervalMs ?? DEFAULT_HEARTBEAT_INTERVAL_MS;
    const timeout = this.options.heartbeatTimeoutMs ?? DEFAULT_HEARTBEAT_TIMEOUT_MS;
    if (interval <= 0) {
      return;
    }
    const beat = (): void => {
      if (this.closed) {
        return;
      }
      const sentAt = this.clock.now();
      this.request('ping', {}, timeout).then(
        () => {
          if (this.closed) {
            return;
          }
          this.latencyMs = this.clock.now() - sentAt;
          this.options.onLatency?.(this.latencyMs);
          this.heartbeatTimer = this.clock.setTimeout(beat, interval);
        },
        () => {
          // A missed heartbeat is a dead link that has not admitted it. Killing
          // it here is what moves the indicator to Offline and disables the
          // controls, rather than leaving taps to disappear into a socket that
          // no longer goes anywhere.
          this.close('heartbeat timed out');
        },
      );
    };
    this.heartbeatTimer = this.clock.setTimeout(beat, interval);
  }

  private stopHeartbeat(): void {
    if (this.heartbeatTimer !== null) {
      this.clock.clearTimeout(this.heartbeatTimer);
      this.heartbeatTimer = null;
    }
  }
}
