/**
 * The install session: everything one installer is doing at one house, today.
 *
 * It owns the survey, the provisioned devices, the checklist state and the
 * outbox, and it writes all four to local storage after every change. It is the
 * object the screens hold, and it is deliberately the *only* thing that knows
 * whether a hub or the cloud is reachable — so that no screen has to decide,
 * separately and probably differently, what to do when the router is not up
 * yet.
 *
 * THE SEQUENCE THIS IS BUILT AROUND
 * --------------------------------
 * Scan a sticker → say which room it is going in → measure the signal where it
 * will actually sit → fit it → tell the hub about it. The last step is the only
 * one that needs a network, it is the last one for that reason, and it is
 * deferrable. Everything before it happens on the phone, in a house, with the
 * router still in its box.
 */

import { parseDeviceQr, type ScannedDevice } from './qr';
import { Outbox, type OutboxOp, type SyncTarget } from './outbox';
import { JsonDocument, type KeyValueStore } from './storage';
import { blankSurvey } from './survey';
import { reconcileExpectations } from './expectations';
import { EMPTY_CHECKLIST, defer, tick, untick, type ChecklistState, type Reachability } from './checklist';
import { addSample, summarise, type SignalSummary } from './signal';
import type { SignalReading, Survey } from './types';

export interface ProvisionedNode {
  readonly name: string;
  readonly deviceType: string;
  readonly mac: string;
  /** Held in memory and in local storage on the installer's phone only. */
  readonly encryptionKey: string;
  readonly host: string;
  /** `null` until the installer says where it is going. */
  readonly room: string | null;
  /** The signal reading taken at its final position, or `null`. */
  readonly signalId: string | null;
  readonly scannedAt: number;
  /** True once the hub has actually accepted it. */
  readonly acceptedByHub: boolean;
}

export interface SessionState {
  readonly survey: Survey;
  readonly nodes: readonly ProvisionedNode[];
  readonly checklist: ChecklistState;
  readonly reachability: Reachability;
  readonly outboxSize: number;
  readonly lastSyncAt: number | null;
  readonly lastSyncError: string | null;
}

const SURVEY_KEY = 'survey';
const NODES_KEY = 'nodes';
const CHECKLIST_KEY = 'checklist';

export interface SessionOptions {
  readonly jobId: string;
  readonly store: KeyValueStore;
  /** Injected time. Nothing here reads a host clock. */
  readonly now: () => number;
}

export class DuplicateNode extends Error {
  constructor(name: string) {
    super(
      `${name} has already been scanned on this job. Scanning the same sticker twice is ` +
        'usually two modules with the same label, which the hub cannot tell apart.',
    );
    this.name = 'DuplicateNode';
  }
}

export class InstallSession {
  private readonly options: SessionOptions;
  private readonly surveyDoc: JsonDocument<Survey>;
  private readonly nodesDoc: JsonDocument<ProvisionedNode[]>;
  private readonly checklistDoc: JsonDocument<ChecklistState>;
  private readonly listeners = new Set<(state: SessionState) => void>();

  readonly outbox: Outbox;

  private survey: Survey;
  private nodes: ProvisionedNode[] = [];
  private checklist: ChecklistState = EMPTY_CHECKLIST;
  private reach: Reachability = { hub: false, cloud: false, mains: true };
  private lastSyncAt: number | null = null;
  private lastSyncError: string | null = null;
  /** Nodes whose provisioning op has been queued at least once. */
  private readonly committed = new Set<string>();

  constructor(options: SessionOptions) {
    this.options = options;
    this.surveyDoc = new JsonDocument<Survey>(options.store, SURVEY_KEY);
    this.nodesDoc = new JsonDocument<ProvisionedNode[]>(options.store, NODES_KEY);
    this.checklistDoc = new JsonDocument<ChecklistState>(options.store, CHECKLIST_KEY);
    this.outbox = new Outbox(options.store);
    this.survey = blankSurvey(options.jobId, options.now());
  }

  /** Restore whatever survived the phone being killed. */
  async load(): Promise<void> {
    this.survey = (await this.surveyDoc.read()) ?? blankSurvey(this.options.jobId, this.options.now());
    this.nodes = (await this.nodesDoc.read()) ?? [];
    this.checklist = (await this.checklistDoc.read()) ?? EMPTY_CHECKLIST;
    await this.outbox.load();
    this.emit();
  }

  snapshot(): SessionState {
    return {
      survey: this.survey,
      nodes: this.nodes,
      checklist: this.checklist,
      reachability: this.reach,
      outboxSize: this.outbox.size,
      lastSyncAt: this.lastSyncAt,
      lastSyncError: this.lastSyncError,
    };
  }

  subscribe(listener: (state: SessionState) => void): () => void {
    this.listeners.add(listener);
    listener(this.snapshot());
    return () => {
      this.listeners.delete(listener);
    };
  }

  /** Tell the session what is reachable. Called by the connection layer. */
  setReachability(reachability: Reachability): void {
    this.reach = reachability;
    this.emit();
  }

  // -------------------------------------------------------------- the survey

  async updateSurvey(mutate: (survey: Survey) => Survey): Promise<void> {
    this.survey = reconcileExpectations(mutate(this.survey));
    await this.surveyDoc.write(this.survey);
    this.emit();
  }

  // ------------------------------------------------------------ provisioning

  /**
   * Step 1 — scan.
   *
   * Works with no network of any kind. The node is recorded on the phone; the
   * hub hears about it whenever the hub exists.
   */
  async scan(payload: string): Promise<ProvisionedNode> {
    const scanned: ScannedDevice = parseDeviceQr(payload);
    if (this.nodes.some((node) => node.name === scanned.name)) {
      throw new DuplicateNode(scanned.name);
    }
    const node: ProvisionedNode = {
      name: scanned.name,
      deviceType: scanned.deviceType,
      mac: scanned.mac,
      encryptionKey: scanned.encryptionKey,
      host: scanned.defaultHost,
      room: null,
      signalId: null,
      scannedAt: this.options.now(),
      acceptedByHub: false,
    };
    this.nodes = [...this.nodes, node];
    await this.persistNodes();
    return node;
  }

  /**
   * Step 2 — say where it is going.
   *
   * The room is what every screen in the customer's app will call this node
   * forever, so it is asked for at the moment the installer is holding the
   * module and standing in the room, not later from a list of MAC addresses.
   */
  async assignRoom(name: string, room: string): Promise<void> {
    const trimmed = room.trim();
    if (trimmed.length === 0) {
      throw new Error('a node needs a room. It is what the customer will see it called.');
    }
    this.nodes = this.nodes.map((node) =>
      node.name === name ? { ...node, room: trimmed } : node,
    );
    await this.persistNodes();
    await this.outbox.enqueue({
      id: `assign_room:${name}`,
      kind: 'assign_room',
      target: 'hub',
      payload: { name, room: trimmed },
      at: this.options.now(),
      after: [`provision_device:${name}`],
    });
    this.emit();
  }

  /**
   * Step 3 — measure the signal where the node will actually sit.
   *
   * Creates the §7.1 row if it does not exist, appends the sample, and links it
   * to the node so that a support call two years later can find the number the
   * installer actually saw.
   */
  async recordSignal(
    name: string,
    dbm: number,
    which: 'open' | 'covered',
    settleSeconds: number,
  ): Promise<SignalSummary> {
    const node = this.nodes.find((candidate) => candidate.name === name);
    if (node === undefined) {
      throw new Error(`no node called ${name} has been scanned on this job`);
    }
    const location = node.room === null ? node.name : `${node.room} (${node.deviceType})`;
    const id = node.signalId ?? `sig_${node.name}`;
    const existing = this.survey.signal.find((reading) => reading.id === id);
    const base: SignalReading = existing ?? {
      id,
      location,
      proposedDevice: node.deviceType,
      openSamples: [],
      coveredSamples: [],
      settleSeconds: 0,
      remedyQuoted: null,
      at: this.options.now(),
    };
    const updated = addSample(
      { ...base, settleSeconds: Math.max(base.settleSeconds, settleSeconds) },
      dbm,
      which,
      this.options.now(),
    );
    await this.updateSurvey((survey) => ({
      ...survey,
      signal: [...survey.signal.filter((reading) => reading.id !== id), updated],
      revision: survey.revision + 1,
      updatedAt: this.options.now(),
    }));
    this.nodes = this.nodes.map((candidate) =>
      candidate.name === name ? { ...candidate, signalId: id } : candidate,
    );
    await this.persistNodes();
    return summarise(updated);
  }

  /**
   * Step 4 — tell the hub.
   *
   * Queued rather than sent. Returns immediately whether or not anything is
   * reachable, and the screen says "waiting for the hub" rather than spinning.
   */
  async commitToHub(name: string): Promise<void> {
    const node = this.nodes.find((candidate) => candidate.name === name);
    if (node === undefined) {
      throw new Error(`no node called ${name} has been scanned on this job`);
    }
    if (node.room === null) {
      throw new Error(
        `${name} has no room yet. Assign it before it goes to the hub, or the customer ` +
          'gets a device called sw_bed1 on their screen.',
      );
    }
    await this.outbox.enqueue({
      id: `provision_device:${name}`,
      kind: 'provision_device',
      target: 'hub',
      payload: {
        name: node.name,
        host: node.host,
        device_type: node.deviceType,
        room: node.room,
        encryption_key: node.encryptionKey,
      },
      at: this.options.now(),
      after: [],
    });
    // Remembered so that `sync` can tell "the hub accepted it" apart from "the
    // op was never queued in the first place".
    this.committed.add(name);
    this.emit();
  }

  /** Mark a node as accepted. Called after the outbox op lands. */
  async markAccepted(name: string): Promise<void> {
    this.nodes = this.nodes.map((node) =>
      node.name === name ? { ...node, acceptedByHub: true } : node,
    );
    await this.persistNodes();
  }

  // -------------------------------------------------------------- checklist

  async tickCheck(id: string): Promise<void> {
    this.checklist = tick(this.checklist, id, this.options.now());
    await this.checklistDoc.write(this.checklist);
    await this.outbox.enqueue({
      id: `commission_step:${id}`,
      kind: 'commission_step',
      target: 'cloud',
      payload: { id, label: id, at: this.options.now() },
      at: this.options.now(),
      after: [],
    });
    this.emit();
  }

  async untickCheck(id: string): Promise<void> {
    this.checklist = untick(this.checklist, id);
    await this.checklistDoc.write(this.checklist);
    this.emit();
  }

  async deferCheck(id: string, reason: string): Promise<void> {
    this.checklist = defer(this.checklist, id, reason);
    await this.checklistDoc.write(this.checklist);
    this.emit();
  }

  // ------------------------------------------------------------------- sync

  /**
   * Push whatever can be pushed.
   *
   * Safe to call whenever anything might have changed — on foreground, on a
   * network change, on a manual tap. It never blocks the UI on a network and it
   * never loses an op it could not send.
   */
  async sync(target: SyncTarget): Promise<{ sent: number; remaining: number }> {
    try {
      const result = await this.outbox.drain(target);
      for (const node of this.nodes) {
        const stillQueued = this.outbox
          .snapshot()
          .ops.some((op: OutboxOp) => op.id === `provision_device:${node.name}`);
        if (!stillQueued && !node.acceptedByHub && this.hasBeenCommitted(node.name)) {
          await this.markAccepted(node.name);
        }
      }
      this.lastSyncAt = this.options.now();
      this.lastSyncError = null;
      this.emit();
      return result;
    } catch (error) {
      this.lastSyncError = error instanceof Error ? error.message : String(error);
      this.emit();
      return { sent: 0, remaining: this.outbox.size };
    }
  }

  private hasBeenCommitted(name: string): boolean {
    return this.committed.has(name);
  }

  private async persistNodes(): Promise<void> {
    await this.nodesDoc.write(this.nodes);
    this.emit();
  }

  private emit(): void {
    const state = this.snapshot();
    for (const listener of [...this.listeners]) {
      listener(state);
    }
  }
}

/**
 * What the installer still owes, in one sentence per item.
 *
 * The header of every installer screen shows this. "Nothing is waiting" is a
 * legitimate and common answer at a house with no internet, and saying it is
 * what stops an installer standing around waiting for a router.
 */
export function pendingSummary(state: SessionState, outboxOps: readonly OutboxOp[]): string {
  const hub = outboxOps.filter((op) => op.target === 'hub').length;
  const cloud = outboxOps.filter((op) => op.target === 'cloud').length;
  if (hub === 0 && cloud === 0) {
    return 'Nothing is waiting to be sent.';
  }
  const parts: string[] = [];
  if (hub > 0) {
    parts.push(
      state.reachability.hub
        ? `${hub} to send to the hub`
        : `${hub} waiting for the hub — it is not on the network yet`,
    );
  }
  if (cloud > 0) {
    parts.push(
      state.reachability.cloud
        ? `${cloud} to send to the cloud`
        : `${cloud} waiting for the internet — the house works without it`,
    );
  }
  return `${parts.join('. ')}. Everything is saved on this phone.`;
}
