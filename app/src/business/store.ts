/**
 * The Business shell's state, and its behaviour on a shop's WiFi.
 *
 * A shop's back office has the worst network in this product's world: a router
 * behind a fridge, four cameras saturating the uplink, and a manager standing
 * next to a metal shutter. So the store is built on two decisions.
 *
 * **The last good data stays on screen, labelled.** A refresh that fails does
 * not blank the feed; it sets {@link BusinessState.error} and leaves
 * {@link BusinessState.loadedAt} where it was, so the screen can say "as of
 * 14:02" instead of showing an empty list that reads as "no incidents". An
 * empty loss feed and an unreachable server look identical to a person and mean
 * opposite things.
 *
 * **A review is applied locally first and posted afterwards.** The manager taps
 * "confirm", the row changes immediately, and the post is retried until it
 * lands. This is *not* a violation of the app's no-queue rule: that rule is
 * about **control** — a command that switches a relay in a house — and it
 * exists because a light that comes on ten minutes later is a light nobody
 * asked for. A review is a durable record, not an actuation; losing it because
 * a shutter was down is the wrong failure. {@link BusinessStore.pendingReviews}
 * is surfaced so the screen can say how many are still in flight.
 */

import { systemClock, type Clock, type TimerHandle } from '../connection/clock';
import { applyReview, type ReviewRequest } from './review';
import type { BusinessApi, ReviewPost, Window } from './api';
import type {
  AttendancePunch,
  BusinessSite,
  CameraReport,
  FootfallCrossing,
  Incident,
  Shift,
} from './types';

export interface BusinessState {
  readonly sites: readonly BusinessSite[];
  readonly incidents: readonly Incident[];
  readonly cameras: readonly CameraReport[];
  readonly punches: readonly AttendancePunch[];
  readonly shifts: readonly Shift[];
  readonly footfall: readonly FootfallCrossing[];
  /** Epoch ms of the last *successful* load. `null` before the first one. */
  readonly loadedAt: number | null;
  readonly loading: boolean;
  /** Why the last attempt failed, or `null`. Shown as a banner, not a modal. */
  readonly error: string | null;
  /** Review actions taken on this phone that the server has not accepted yet. */
  readonly pendingReviews: number;
}

const EMPTY: BusinessState = {
  sites: [],
  incidents: [],
  cameras: [],
  punches: [],
  shifts: [],
  footfall: [],
  loadedAt: null,
  loading: false,
  error: null,
  pendingReviews: 0,
};

export type BusinessListener = (state: BusinessState) => void;

export interface BusinessStoreOptions {
  readonly api: BusinessApi;
  /**
   * Injected time and timers, shared with the connection layer.
   *
   * The same {@link Clock} the consumer shell's socket, command gate and
   * discovery run on -- `systemClock` in production, a `VirtualClock` in the
   * tests. One clock rather than two is what lets a test step a review's
   * sixty-second backoff without waiting sixty seconds, and it is why nothing
   * in this file calls `Date.now()` or the global `setTimeout`.
   */
  readonly clock?: Clock;
  /**
   * Retry backoff for a failed review post, in ms per attempt.
   *
   * The last entry repeats: a manager who confirmed a loss and then walked out
   * of WiFi range should still have that confirmation land when they come
   * back, not have the phone stop trying after four minutes.
   */
  readonly retryDelaysMs?: readonly number[];
}

export const DEFAULT_RETRY_DELAYS_MS: readonly number[] = [1000, 4000, 15_000, 60_000];

export class BusinessStore {
  private state: BusinessState = EMPTY;
  private readonly listeners = new Set<BusinessListener>();
  private readonly options: BusinessStoreOptions;
  private readonly clock: Clock;
  private readonly retryDelaysMs: readonly number[];
  private outbox: ReviewPost[] = [];
  private flushing = false;
  private retryHandle: TimerHandle | null = null;
  /** How many times the head of the outbox has been refused in a row. */
  private consecutiveFailures = 0;

  constructor(options: BusinessStoreOptions) {
    this.options = options;
    this.clock = options.clock ?? systemClock;
    const delays = options.retryDelaysMs ?? DEFAULT_RETRY_DELAYS_MS;
    if (delays.length === 0) {
      throw new Error(
        'BusinessStore needs at least one retry delay. An empty list means a ' +
          'review that failed once is never retried, which is the failure this ' +
          'outbox exists to prevent.',
      );
    }
    this.retryDelaysMs = delays;
  }

  snapshot(): BusinessState {
    return this.state;
  }

  /** Milliseconds until the next automatic retry, or `null` if none is armed. */
  get retryArmed(): boolean {
    return this.retryHandle !== null;
  }

  /**
   * Stop the retry timer. Call when the shell unmounts.
   *
   * Queued reviews are *not* discarded -- they are still in `pendingReviews`
   * and a later `flush()` sends them. Dropping a manager's confirmation
   * because a screen closed is exactly the failure this outbox exists for.
   */
  stop(): void {
    this.cancelRetry();
  }

  subscribe(listener: BusinessListener): () => void {
    this.listeners.add(listener);
    listener(this.state);
    return () => {
      this.listeners.delete(listener);
    };
  }

  /** Review posts this phone still owes the server. */
  get pendingReviews(): readonly ReviewPost[] {
    return this.outbox;
  }

  /**
   * Load everything the Business screens read.
   *
   * Partial failure is total failure for the *refresh*, not for the *screen*:
   * one rejected request leaves the whole previous snapshot in place, because a
   * feed showing yesterday's incidents next to today's camera health is worse
   * than a feed that says it is stale.
   */
  async refresh(window: Window, siteIds?: readonly string[]): Promise<void> {
    this.patch({ loading: true });
    try {
      const [sites, incidents, cameras, punches, shifts, footfall] = await Promise.all([
        this.options.api.sites(),
        this.options.api.incidents(window, siteIds),
        this.options.api.cameras(siteIds),
        this.options.api.punches(window, siteIds),
        this.options.api.shifts(window, siteIds),
        this.options.api.footfall(window, siteIds),
      ]);
      this.patch({
        sites,
        incidents: this.mergeLocal(incidents),
        cameras,
        punches,
        shifts,
        footfall,
        loadedAt: this.clock.now(),
        loading: false,
        error: null,
      });
    } catch (error) {
      this.patch({ loading: false, error: describe(error) });
    }
    await this.flush();
  }

  /**
   * Take a review action.
   *
   * Applies locally, then posts. Throws only when the *local* transition is
   * illegal — a network failure is not the caller's problem and does not undo
   * the manager's tap.
   */
  async review(incidentId: string, request: ReviewRequest): Promise<void> {
    const incident = this.state.incidents.find((row) => row.id === incidentId);
    if (incident === undefined) {
      throw new Error(`no incident ${incidentId} in this feed`);
    }
    const updated = applyReview(incident, request);
    this.patch({
      incidents: this.state.incidents.map((row) => (row.id === incidentId ? updated : row)),
    });
    this.outbox = [
      ...this.outbox,
      {
        incidentId,
        action: request.action,
        actor: request.actor,
        note: request.note ?? null,
        at: request.at,
      },
    ];
    this.patch({ pendingReviews: this.outbox.length });
    await this.flush();
  }

  /**
   * Push queued reviews.
   *
   * In order, stopping at the first failure: two actions on one incident are
   * ordered, and posting the second after the first was refused would put the
   * server in a state the phone never showed anybody.
   */
  async flush(): Promise<void> {
    if (this.flushing) {
      return;
    }
    this.flushing = true;
    this.cancelRetry();
    try {
      while (this.outbox.length > 0) {
        const next = this.outbox[0]!;
        try {
          const accepted = await this.options.api.postReview(next);
          this.outbox = this.outbox.slice(1);
          this.consecutiveFailures = 0;
          this.patch({
            incidents: this.state.incidents.map((row) =>
              row.id === accepted.id ? accepted : row,
            ),
            pendingReviews: this.outbox.length,
          });
        } catch (error) {
          this.patch({ error: describe(error), pendingReviews: this.outbox.length });
          this.armRetry();
          return;
        }
      }
      this.consecutiveFailures = 0;
    } finally {
      this.flushing = false;
    }
  }

  /**
   * Schedule the next attempt at the head of the outbox.
   *
   * This is the half that was missing: `retryDelaysMs` and
   * {@link DEFAULT_RETRY_DELAYS_MS} were declared, exported and documented as
   * "retried until it lands", and nothing ever rescheduled anything. A review
   * that failed once sat in the outbox until the manager happened to pull to
   * refresh -- and the case where that never happens is the manager who
   * confirms a loss and puts the phone in their pocket.
   *
   * The backoff walks the list and then repeats its last entry forever. It
   * does not give up: unlike a control command, a review is a durable record,
   * and the app's no-queue rule is deliberately about actuation only.
   */
  private armRetry(): void {
    if (this.outbox.length === 0) {
      return;
    }
    const index = Math.min(this.consecutiveFailures, this.retryDelaysMs.length - 1);
    const delay = this.retryDelaysMs[index]!;
    this.consecutiveFailures += 1;
    this.retryHandle = this.clock.setTimeout(() => {
      this.retryHandle = null;
      void this.flush();
    }, delay);
  }

  private cancelRetry(): void {
    if (this.retryHandle !== null) {
      this.clock.clearTimeout(this.retryHandle);
      this.retryHandle = null;
    }
  }

  /**
   * Keep local decisions on top of a fresh server list.
   *
   * A refresh that arrives while a review is still queued must not roll the row
   * back to `new` under the manager's finger.
   */
  private mergeLocal(fresh: readonly Incident[]): Incident[] {
    if (this.outbox.length === 0) {
      return [...fresh];
    }
    const pending = new Set(this.outbox.map((post) => post.incidentId));
    const local = new Map(this.state.incidents.map((row) => [row.id, row]));
    return fresh.map((row) => (pending.has(row.id) ? (local.get(row.id) ?? row) : row));
  }

  private patch(change: Partial<BusinessState>): void {
    this.state = { ...this.state, ...change };
    for (const listener of [...this.listeners]) {
      listener(this.state);
    }
  }
}

function describe(error: unknown): string {
  if (error instanceof Error) {
    return error.message;
  }
  return String(error);
}
