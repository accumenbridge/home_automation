/**
 * Time, injected.
 *
 * `docs/architecture.md` rule 1 says all time in the simulator is virtual. The
 * same reasoning applies to the phone client, for a different reason: the
 * connection layer is a state machine whose interesting behaviour is *timeouts*
 * -- a probe that does not answer, a command that gets no reply, a heartbeat
 * that goes unanswered, a reconnect backoff. Every one of those is a test that
 * either advances a number or waits in real seconds, and a suite that waits is
 * a suite nobody runs before pushing.
 *
 * So nothing in `src/connection` or `src/api` calls `Date.now()` or the global
 * `setTimeout` directly. They take a {@link Clock}. Production passes
 * {@link systemClock}; tests pass a {@link VirtualClock} and step it.
 */

export type TimerHandle = number;

export interface Clock {
  /** Milliseconds since an arbitrary but monotonic-enough epoch. */
  now(): number;
  setTimeout(fn: () => void, delayMs: number): TimerHandle;
  clearTimeout(handle: TimerHandle): void;
}

/** The real one. The only place in the app permitted to read the host clock. */
export const systemClock: Clock = {
  now: () => Date.now(),
  setTimeout: (fn, delayMs) =>
    globalThis.setTimeout(fn, delayMs) as unknown as TimerHandle,
  clearTimeout: (handle) =>
    globalThis.clearTimeout(handle as unknown as ReturnType<typeof setTimeout>),
};

interface ScheduledTask {
  readonly handle: TimerHandle;
  readonly dueAt: number;
  /** Tie-break so tasks scheduled for the same instant run in schedule order. */
  readonly seq: number;
  readonly fn: () => void;
}

/**
 * A clock a test drives by hand.
 *
 * `advance(ms)` moves time forward in due-time order, running each callback at
 * *its own* due instant rather than at the end of the step -- so a timer that
 * schedules another timer 10 ms out inside a 100 ms advance still fires within
 * the same call, at the right `now()`.
 */
export class VirtualClock implements Clock {
  private current: number;
  private nextHandle = 1;
  private seq = 0;
  private tasks: ScheduledTask[] = [];

  constructor(startMs = 0) {
    this.current = startMs;
  }

  now(): number {
    return this.current;
  }

  setTimeout(fn: () => void, delayMs: number): TimerHandle {
    const handle = this.nextHandle++;
    this.tasks.push({
      handle,
      dueAt: this.current + Math.max(0, delayMs),
      seq: this.seq++,
      fn,
    });
    return handle;
  }

  clearTimeout(handle: TimerHandle): void {
    this.tasks = this.tasks.filter((task) => task.handle !== handle);
  }

  /** How many timers are outstanding. A leak detector for tests. */
  get pendingTimers(): number {
    return this.tasks.length;
  }

  /** Move time forward, firing everything that comes due on the way. */
  advance(deltaMs: number): void {
    const target = this.current + Math.max(0, deltaMs);
    for (;;) {
      const due = this.dueBefore(target);
      if (due === null) {
        break;
      }
      this.tasks = this.tasks.filter((task) => task.handle !== due.handle);
      this.current = due.dueAt;
      due.fn();
    }
    this.current = target;
  }

  /** Fire everything outstanding, however far out, in due order. */
  runAll(limit = 10000): void {
    let fired = 0;
    while (this.tasks.length > 0) {
      if (fired++ >= limit) {
        throw new Error(
          `VirtualClock.runAll fired ${limit} timers without draining: ` +
            'something is rescheduling itself forever.',
        );
      }
      const next = this.tasks.reduce((best, task) =>
        task.dueAt < best.dueAt || (task.dueAt === best.dueAt && task.seq < best.seq)
          ? task
          : best,
      );
      this.tasks = this.tasks.filter((task) => task.handle !== next.handle);
      this.current = next.dueAt;
      next.fn();
    }
  }

  private dueBefore(target: number): ScheduledTask | null {
    let best: ScheduledTask | null = null;
    for (const task of this.tasks) {
      if (task.dueAt > target) {
        continue;
      }
      if (
        best === null ||
        task.dueAt < best.dueAt ||
        (task.dueAt === best.dueAt && task.seq < best.seq)
      ) {
        best = task;
      }
    }
    return best;
  }
}

/**
 * Let every already-resolved promise callback run.
 *
 * The connection layer is promise-based, so stepping a {@link VirtualClock} is
 * only half of "let time pass": the timer callback resolves a promise, and the
 * `.then` attached to it runs on the microtask queue afterwards. Tests await
 * this between steps.
 */
export async function flushMicrotasks(rounds = 8): Promise<void> {
  for (let i = 0; i < rounds; i += 1) {
    await Promise.resolve();
  }
}
