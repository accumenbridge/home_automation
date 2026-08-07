/**
 * The rule this whole file exists to enforce:
 *
 *   **A control command that cannot be delivered now fails visibly and is
 *   discarded. It is never stored, never queued, and never replayed.**
 *
 * WHY, CONCRETELY
 * ---------------
 * A person taps the bedroom light at 21:00. The phone has walked out of WiFi
 * range and the tap does not reach the hub. An app with an outbox holds that
 * tap, and at 02:00 the phone reassociates with the house network on the
 * bedside table and the outbox drains. The light comes on over two sleeping
 * people.
 *
 * There is no version of that story where the customer forgives the product.
 * A tap that did nothing is a failure they can retry -- they are standing
 * there, they can see it did not work, and they press again. A tap that fires
 * five hours later is a failure of the thing the product is actually selling,
 * which is the belief that the house does what it is told and nothing else.
 * You can recover from a bug. You cannot recover from a customer who has
 * decided the house acts on its own.
 *
 * The same reasoning already runs on the other side of the wire:
 * `ApiModule.control` in `hub/veyviz_agent/api.py` answers 503 for a device
 * that is not connected rather than holding the command, with the identical
 * comment. Both ends refuse independently, because a rule enforced in one place
 * is a rule that survives exactly until someone adds a helper.
 *
 * HOW IT IS ENFORCED HERE
 * -----------------------
 * There is no collection in this module that a command can sit in. The only
 * container is {@link CommandGate.pending}, which holds *in-flight* attempts --
 * frames already written to an open socket, waiting for the hub's answer -- and
 * {@link CommandGate.discardAll} empties it, rejecting every one, the instant
 * the link goes. Reconnect logic cannot replay them because after a disconnect
 * there is nothing left to replay: the promises are already settled and the map
 * is already empty.
 *
 * {@link CommandGate.queueDepth} is a getter that returns the literal `0`. It
 * is there so a test can assert on it and so a reader who is looking for the
 * outbox finds this comment instead.
 */

import type { Clock } from './clock';
import {
  BadCommandError,
  CommandTimeoutError,
  ConnectionError,
  ControlUnavailableError,
  LinkLostError,
  hubError,
} from './errors';
import type { EntityState } from './types';
import { isEntityKey, readEntityState } from './protocol';

/** Why an attempt never made it, or did not complete. */
export type DiscardReason =
  | 'offline'
  | 'link-lost'
  | 'timeout'
  | 'refused-by-hub'
  | 'bad-key';

/** One discarded attempt, kept for the diagnostics page and for the UI. */
export interface DiscardRecord {
  readonly attempt: number;
  readonly key: string;
  readonly command: Readonly<Record<string, unknown>>;
  readonly reason: DiscardReason;
  readonly at: number;
  readonly detail: string;
}

/** The hub confirmed the command and told the app what the entity now reads. */
export interface CommandResult {
  readonly key: string;
  readonly state: EntityState;
  /** Round trip in milliseconds, on the injected clock. */
  readonly roundTripMs: number;
}

/**
 * What the gate needs from a link. `HubSocket` implements it.
 *
 * `ready` is read at the moment of the send and never cached: the whole
 * question is whether this frame goes out *now*.
 */
export interface GateLink {
  readonly ready: boolean;
  /**
   * Write one frame and resolve with the hub's reply body.
   *
   * Must reject if the socket closes before the reply arrives, and must not
   * retry internally.
   */
  request(
    op: 'command',
    fields: Record<string, unknown>,
    timeoutMs: number,
  ): Promise<Record<string, unknown>>;
}

interface PendingAttempt {
  readonly attempt: number;
  readonly key: string;
  readonly command: Readonly<Record<string, unknown>>;
  readonly startedAt: number;
  reject(error: ConnectionError): void;
}

export interface CommandGateOptions {
  /**
   * How long a command may be in flight before it is given up on.
   *
   * Short on purpose. On the LAN a round trip is single-digit milliseconds; on
   * the tunnel it is a few hundred. Anything past this is a link that is gone
   * but has not admitted it yet, and a person staring at a spinner for eight
   * seconds has already reached for the wall switch.
   */
  timeoutMs?: number;
  /** How many discard records to keep. Diagnostics only. */
  historyLimit?: number;
}

export const DEFAULT_COMMAND_TIMEOUT_MS = 4000;

export class CommandGate {
  private readonly clock: Clock;
  private readonly timeoutMs: number;
  private readonly historyLimit: number;
  private readonly pending = new Map<number, PendingAttempt>();
  private readonly history: DiscardRecord[] = [];
  private nextAttempt = 1;

  /** Commands the hub confirmed. */
  accepted = 0;
  /** Commands that failed and were thrown away. Never "pending later". */
  discarded = 0;

  constructor(clock: Clock, options: CommandGateOptions = {}) {
    this.clock = clock;
    this.timeoutMs = options.timeoutMs ?? DEFAULT_COMMAND_TIMEOUT_MS;
    this.historyLimit = options.historyLimit ?? 50;
  }

  /**
   * Always zero. There is no queue.
   *
   * Kept as a public member so the invariant is assertable from a test rather
   * than only stated in a comment, and so that a future change which introduces
   * an outbox has to delete this line and explain itself in the diff.
   */
  get queueDepth(): 0 {
    return 0;
  }

  /** Frames already on an open socket, waiting for the hub's answer. */
  get inFlight(): number {
    return this.pending.size;
  }

  /** Discarded attempts, oldest first. */
  discards(): readonly DiscardRecord[] {
    return this.history;
  }

  /**
   * Send one control command, or fail.
   *
   * @param link The live link, or `null` when there is none. `null` and a link
   *   whose `ready` is false are the same answer: discarded, immediately.
   */
  async send(
    link: GateLink | null,
    key: string,
    command: Readonly<Record<string, unknown>>,
  ): Promise<CommandResult> {
    const attempt = this.nextAttempt++;

    if (!isEntityKey(key)) {
      throw this.discard(attempt, key, command, 'bad-key', `'${String(key)}' is not a device.entity key`);
    }

    // The gate, in one line. Read at send time; never cached, never awaited
    // across, never deferred.
    if (link === null || !link.ready) {
      throw this.discard(
        attempt,
        key,
        command,
        'offline',
        'no link to the hub at the moment of the tap',
      );
    }

    const startedAt = this.clock.now();
    const lost = new Promise<never>((_resolve, reject) => {
      this.pending.set(attempt, { attempt, key, command, startedAt, reject });
    });
    // Nothing observes this promise unless it rejects; keep Node quiet about it.
    lost.catch(() => undefined);

    try {
      const body = await Promise.race([
        link.request('command', { key, ...command }, this.timeoutMs),
        lost,
      ]);
      if (body['ok'] !== true) {
        throw this.discard(attempt, key, command, 'refused-by-hub', String(body['error'] ?? 'refused'), hubError(body));
      }
      this.accepted += 1;
      return {
        key,
        state: readEntityState(body),
        roundTripMs: this.clock.now() - startedAt,
      };
    } catch (error) {
      if (error instanceof ConnectionError) {
        // A discard() call already recorded this one.
        if (!this.history.some((record) => record.attempt === attempt)) {
          const reason: DiscardReason =
            error.code === 'timeout'
              ? 'timeout'
              : error.code === 'link-lost' || error.code === 'offline'
                ? 'link-lost'
                : 'refused-by-hub';
          this.record(attempt, key, command, reason, error.message);
        }
        throw error;
      }
      throw this.discard(
        attempt,
        key,
        command,
        'link-lost',
        error instanceof Error ? error.message : String(error),
      );
    } finally {
      this.pending.delete(attempt);
    }
  }

  /**
   * Fail every in-flight command **and forget it**.
   *
   * Called by the manager the instant a link closes, before any reconnect is
   * even scheduled. After this returns, `inFlight` is 0 and there is no object
   * anywhere in the app that remembers what was being sent -- which is what
   * makes "never replayed after a reconnect" a structural fact rather than a
   * promise about the reconnect code.
   */
  discardAll(reason: 'link-lost' | 'timeout' | 'offline', detail: string): number {
    const attempts = [...this.pending.values()];
    this.pending.clear();
    for (const attempt of attempts) {
      const error =
        reason === 'timeout'
          ? new CommandTimeoutError(this.timeoutMs)
          : reason === 'offline'
            ? new ControlUnavailableError(detail)
            : new LinkLostError(detail);
      this.record(
        attempt.attempt,
        attempt.key,
        attempt.command,
        reason === 'offline' ? 'offline' : reason,
        detail,
      );
      attempt.reject(error);
    }
    return attempts.length;
  }

  private discard(
    attempt: number,
    key: string,
    command: Readonly<Record<string, unknown>>,
    reason: DiscardReason,
    detail: string,
    error?: ConnectionError,
  ): ConnectionError {
    this.record(attempt, key, command, reason, detail);
    if (error !== undefined) {
      return error;
    }
    if (reason === 'bad-key') {
      return new BadCommandError(detail);
    }
    if (reason === 'offline') {
      return new ControlUnavailableError(detail);
    }
    if (reason === 'timeout') {
      return new CommandTimeoutError(this.timeoutMs);
    }
    return new LinkLostError(detail);
  }

  private record(
    attempt: number,
    key: string,
    command: Readonly<Record<string, unknown>>,
    reason: DiscardReason,
    detail: string,
  ): void {
    this.discarded += 1;
    this.history.push({
      attempt,
      key,
      command: { ...command },
      reason,
      at: this.clock.now(),
      detail,
    });
    if (this.history.length > this.historyLimit) {
      this.history.splice(0, this.history.length - this.historyLimit);
    }
  }
}
