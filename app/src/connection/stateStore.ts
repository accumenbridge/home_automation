/**
 * Last known state, and the honesty about it.
 *
 * When the link drops, this store is **not** cleared. That is a deliberate
 * departure from what the hub does on its side of the wire: `sim.esphome_api`'s
 * `APIClient` invalidates its whole cache on a disconnect, because a hub acting
 * on a value from before the link died would be acting on a guess (rule 3).
 *
 * The app is not acting on anything. It is showing a person what their house
 * was doing a moment ago, and "the tank was 62 % when we last heard, and we
 * have not heard since 21:14" is strictly more useful than a screen of dashes.
 * The two are only compatible because of the second half of the arrangement:
 * every value carries {@link CachedEntityState.stale}, and while stale is set
 * the controls are dead. The customer can look; they cannot act on stale data,
 * and neither can the app.
 */

import type { CachedEntityState, EntityState } from './types';

export class StateStore {
  private readonly entries = new Map<string, CachedEntityState>();
  private staleFlag = false;
  private lastFreshAt: number | null = null;

  /** Is everything in here from a link that is now gone? */
  get stale(): boolean {
    return this.staleFlag;
  }

  /** Clock reading of the last update that arrived over a live link. */
  get freshAt(): number | null {
    return this.lastFreshAt;
  }

  get size(): number {
    return this.entries.size;
  }

  get(key: string): CachedEntityState | undefined {
    return this.entries.get(key);
  }

  /**
   * A reading, or an explicit unknown for a key nobody has ever mentioned.
   *
   * Screens call this rather than `get`, so "no such entity" and "entity whose
   * value the hub could not measure" render identically -- as unknown. There is
   * no third rendering, because there is no third thing a person can do about
   * it.
   */
  read(key: string): CachedEntityState {
    return (
      this.entries.get(key) ?? {
        value: null,
        available: false,
        at: 0,
        stale: this.staleFlag,
      }
    );
  }

  all(): ReadonlyMap<string, CachedEntityState> {
    return this.entries;
  }

  /**
   * Apply one push. Returns the stored entry if it changed anything, else null.
   *
   * "Changed" includes the availability flag and the stale flag, not just the
   * value: an entity going unavailable is exactly the event a screen must
   * repaint for, and it usually arrives with the same `value` it had before.
   */
  apply(key: string, state: EntityState, at: number): CachedEntityState | null {
    const previous = this.entries.get(key);
    const next: CachedEntityState = {
      value: state.value,
      available: state.available,
      at,
      stale: false,
    };
    this.lastFreshAt = at;
    if (
      previous !== undefined &&
      previous.value === next.value &&
      previous.available === next.available &&
      previous.stale === next.stale
    ) {
      return null;
    }
    this.entries.set(key, next);
    return next;
  }

  /** Apply a whole snapshot. Returns only what actually moved. */
  applySnapshot(
    states: ReadonlyMap<string, EntityState>,
    at: number,
  ): Map<string, CachedEntityState> {
    const changed = new Map<string, CachedEntityState>();
    for (const [key, state] of states) {
      const next = this.apply(key, state, at);
      if (next !== null) {
        changed.set(key, next);
      }
    }
    this.staleFlag = false;
    return changed;
  }

  /**
   * Mark everything stale. Called the instant a link is lost.
   *
   * Values are kept; only their trustworthiness changes. Returns every entry,
   * because every widget on screen has to repaint into its disabled form.
   */
  markStale(): Map<string, CachedEntityState> {
    const changed = new Map<string, CachedEntityState>();
    if (this.staleFlag) {
      return changed;
    }
    this.staleFlag = true;
    for (const [key, entry] of this.entries) {
      const next: CachedEntityState = { ...entry, stale: true };
      this.entries.set(key, next);
      changed.set(key, next);
    }
    return changed;
  }

  /** Clear stale without new data. Used when a link comes back up. */
  markFresh(): void {
    this.staleFlag = false;
  }

  /**
   * Forget everything.
   *
   * Called when the app switches to a *different site*, and only then. It is
   * never called on a disconnect -- that is the whole point of this class.
   */
  clear(): void {
    this.entries.clear();
    this.staleFlag = false;
    this.lastFreshAt = null;
  }
}
