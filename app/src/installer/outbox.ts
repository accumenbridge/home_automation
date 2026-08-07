/**
 * The outbox: everything the installer did that a server has not heard about.
 *
 * THIS IS THE HEART OF THE INSTALLER SHELL
 * ----------------------------------------
 * A node is provisioned *before* the house has working WiFi. That is not an
 * edge case, it is the sequence: the installer arrives, the router is not
 * configured, the hub is in a box, and the first thing that happens is that
 * modules go into a distribution board. Everything the installer does for the
 * next two hours has to be recorded on the phone and pushed later, possibly
 * from the van, possibly from the office car park.
 *
 * SO WHY IS THIS NOT A VIOLATION OF THE APP'S NO-QUEUE RULE?
 * ----------------------------------------------------------
 * `src/connection/commandGate.ts` discards an undeliverable **command**,
 * because a command switches a relay and a relay that switches ten minutes
 * later is a light nobody asked for. Nothing in this file is a command.
 * Everything in it is a **record**: a device's identity, a room name, a survey
 * answer, a photograph, a signature. Losing a record because a shop's WiFi was
 * down is the wrong failure, and re-applying one late changes nothing in the
 * physical world. The two rules point in opposite directions because the two
 * kinds of message are opposite kinds of thing.
 *
 * Every operation is therefore **idempotent by key**, so a retry after an
 * ambiguous failure cannot create a second device or a second signature.
 */

import { JsonDocument, type KeyValueStore } from './storage';

export type OutboxOpKind =
  | 'provision_device'
  | 'assign_room'
  | 'set_site'
  | 'upload_photo'
  | 'submit_survey'
  | 'submit_signoff'
  | 'commission_step';

/** Where an operation has to land before it counts as done. */
export type OutboxTarget = 'hub' | 'cloud';

export interface OutboxOp {
  /** Idempotency key. The same logical action always produces the same id. */
  readonly id: string;
  readonly kind: OutboxOpKind;
  readonly target: OutboxTarget;
  readonly payload: Readonly<Record<string, unknown>>;
  /** Epoch ms the installer did the thing, not when it was sent. */
  readonly at: number;
  readonly attempts: number;
  readonly lastError: string | null;
  /**
   * Ops that must land first. Provisioning a device before the site exists
   * fails on the hub in a way that is hard to read on a phone in a stairwell.
   */
  readonly after: readonly string[];
}

export interface SyncTarget {
  /** Push one operation. Resolve on success, reject to keep it queued. */
  send(op: OutboxOp): Promise<void>;
  /** Is this target reachable right now? Cheap; called before every drain. */
  reachable(target: OutboxTarget): boolean;
}

export interface OutboxSnapshot {
  readonly ops: readonly OutboxOp[];
  readonly waitingOnHub: number;
  readonly waitingOnCloud: number;
  readonly failing: readonly OutboxOp[];
}

export const OUTBOX_KEY = 'outbox';

/**
 * A durable, ordered, idempotent queue.
 *
 * Ordered because provisioning is ordered. Durable because the phone will be
 * killed. Idempotent because the network will lie about whether something
 * arrived.
 */
export class Outbox {
  private ops: OutboxOp[] = [];
  private readonly document: JsonDocument<OutboxOp[]>;
  private readonly listeners = new Set<(snapshot: OutboxSnapshot) => void>();
  private draining = false;

  constructor(store: KeyValueStore) {
    this.document = new JsonDocument<OutboxOp[]>(store, OUTBOX_KEY);
  }

  /** Load whatever survived the app being killed. Call once at startup. */
  async load(): Promise<void> {
    this.ops = (await this.document.read()) ?? [];
    this.emit();
  }

  snapshot(): OutboxSnapshot {
    return {
      ops: this.ops,
      waitingOnHub: this.ops.filter((op) => op.target === 'hub').length,
      waitingOnCloud: this.ops.filter((op) => op.target === 'cloud').length,
      failing: this.ops.filter((op) => op.attempts >= 3),
    };
  }

  subscribe(listener: (snapshot: OutboxSnapshot) => void): () => void {
    this.listeners.add(listener);
    listener(this.snapshot());
    return () => {
      this.listeners.delete(listener);
    };
  }

  get size(): number {
    return this.ops.length;
  }

  /**
   * Queue an operation.
   *
   * Enqueuing the same id twice replaces the payload rather than adding a
   * second entry: an installer who corrects a room name before the van has
   * signal must not produce two writes, and the second one arriving first would
   * put the wrong name on the wall.
   */
  async enqueue(
    op: Omit<OutboxOp, 'attempts' | 'lastError'> & { attempts?: number },
  ): Promise<void> {
    const entry: OutboxOp = {
      ...op,
      attempts: op.attempts ?? 0,
      lastError: null,
    };
    const existing = this.ops.findIndex((candidate) => candidate.id === entry.id);
    if (existing >= 0) {
      this.ops = this.ops.map((candidate, index) => (index === existing ? entry : candidate));
    } else {
      this.ops = [...this.ops, entry];
    }
    await this.persist();
  }

  /**
   * Push what can be pushed.
   *
   * Order is preserved *per target*: an op waiting on the cloud does not block
   * one waiting on the hub, because on an install day the hub is usually there
   * long before the internet is. Within a target, the first failure stops the
   * drain — the queue is ordered because provisioning is ordered, and pushing
   * past a failure would apply a room assignment to a device that does not
   * exist yet.
   */
  async drain(sync: SyncTarget): Promise<{ sent: number; remaining: number }> {
    if (this.draining) {
      return { sent: 0, remaining: this.ops.length };
    }
    this.draining = true;
    let sent = 0;
    try {
      for (const target of ['hub', 'cloud'] as const) {
        if (!sync.reachable(target)) {
          continue;
        }
        for (;;) {
          const next = this.ops.find(
            (op) => op.target === target && this.dependenciesMet(op),
          );
          if (next === undefined) {
            break;
          }
          try {
            await sync.send(next);
            this.ops = this.ops.filter((op) => op.id !== next.id);
            sent += 1;
            await this.persist();
          } catch (error) {
            this.ops = this.ops.map((op) =>
              op.id === next.id
                ? {
                    ...op,
                    attempts: op.attempts + 1,
                    lastError: error instanceof Error ? error.message : String(error),
                  }
                : op,
            );
            await this.persist();
            break;
          }
        }
      }
    } finally {
      this.draining = false;
    }
    return { sent, remaining: this.ops.length };
  }

  /** Drop one op. Used only by a human, from the outbox screen. */
  async discard(id: string): Promise<void> {
    this.ops = this.ops.filter((op) => op.id !== id);
    await this.persist();
  }

  private dependenciesMet(op: OutboxOp): boolean {
    const pending = new Set(this.ops.map((candidate) => candidate.id));
    return op.after.every((dependency) => !pending.has(dependency));
  }

  private async persist(): Promise<void> {
    await this.document.write(this.ops);
    this.emit();
  }

  private emit(): void {
    const snapshot = this.snapshot();
    for (const listener of [...this.listeners]) {
      listener(snapshot);
    }
  }
}

/**
 * What a queued operation means, in words a customer standing next to the
 * installer could hear without alarm.
 *
 * The outbox screen shows these. "3 pending writes" is engineering; "3 things
 * to send to the hub when the WiFi is up" is what the installer needs to be
 * able to say out loud.
 */
export function describeOp(op: OutboxOp): string {
  switch (op.kind) {
    case 'provision_device':
      return `Add ${String(op.payload['name'] ?? 'a device')} to the hub`;
    case 'assign_room':
      return `Put ${String(op.payload['name'] ?? 'a device')} in ${String(
        op.payload['room'] ?? 'a room',
      )}`;
    case 'set_site':
      return 'Save the site details';
    case 'upload_photo':
      return `Upload ${String(op.payload['filename'] ?? 'a photograph')}`;
    case 'submit_survey':
      return 'Send the survey sheet to the office';
    case 'submit_signoff':
      return 'Send the signed handover';
    case 'commission_step':
      return `Record "${String(op.payload['label'] ?? 'a commissioning step')}"`;
    default:
      return op.kind;
  }
}
