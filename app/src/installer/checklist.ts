/**
 * The commissioning checklist.
 *
 * Two kinds of item, and the difference is the whole design:
 *
 * * **Local** items can be done with nothing but the phone and the module: scan
 *   the sticker, name the room, take a reading, prove a wall switch works with
 *   the hub unplugged. They are never blocked and never deferred.
 * * **Cloud or hub** items need something that may not exist yet: the hub on
 *   the network, the router configured, the site registered. Every one of them
 *   is **deferrable**, and the screen must say so *on the item* — not in a help
 *   page — because an installer who cannot tell the difference between "this
 *   needs the internet, do it later" and "this failed" will either stand in a
 *   hallway waiting for a router, or leave without doing it at all.
 *
 * `blocking` is separate from `needs`. A blocking item stops the job being
 * signed off; a non-blocking one is a nice-to-have. The fail-open relay check
 * is blocking and has no dependency on anything but the module, which is the
 * combination that matters: the safety check can always be done, on site, now.
 */

import type { Survey } from './types';

export type Dependency = 'none' | 'hub' | 'cloud' | 'mains';

export interface ChecklistItem {
  readonly id: string;
  readonly section: string;
  readonly label: string;
  /** What the installer actually does. Shown under the label. */
  readonly detail: string;
  readonly needs: Dependency;
  /** Stops sign-off when unticked. */
  readonly blocking: boolean;
  /** `null` means it always applies. */
  readonly appliesTo: ((survey: Survey) => boolean) | null;
}

export const CHECKLIST: readonly ChecklistItem[] = [
  {
    id: 'modules-fitted',
    section: 'Physical',
    label: 'Every module is fitted and the terminals are torqued',
    detail: 'Pull-test each conductor. A loose neutral in a DB is a fire, not a fault.',
    needs: 'none',
    blocking: true,
    appliesTo: null,
  },
  {
    id: 'fail-open-relays',
    section: 'Safety',
    label: 'Geyser, pump and any motor are on fail-open channels',
    detail:
      'Channel 4 only, non-latching. Confirm against the survey. Firmware refuses an ' +
      'unsafe channel at construction, but it cannot know which wire you landed where.',
    needs: 'none',
    blocking: true,
    appliesTo: null,
  },
  {
    id: 'sockets-fail-open',
    section: 'Safety',
    label: 'Any general-purpose socket that could take a heater is fail-open',
    detail:
      'An iron, a room heater or an immersion rod can be plugged into a socket the day ' +
      'after you leave. Firmware cannot enforce this one. You are the enforcement.',
    needs: 'none',
    blocking: true,
    appliesTo: null,
  },
  {
    id: 'wall-switch-hub-off',
    section: 'Safety',
    label: 'Every wall switch works with the hub unplugged',
    detail:
      'Unplug the hub. Flip every automated switch. This proves the reflex is on the ' +
      'device, which is the promise the whole product rests on.',
    needs: 'none',
    blocking: true,
    appliesTo: null,
  },
  {
    id: 'power-cycle-restore',
    section: 'Safety',
    label: 'Kill the supply and confirm the geyser and pump come back OFF',
    detail:
      'Switch the main off with them on, then back on. They must not re-energise. ' +
      'Do this in front of the customer.',
    needs: 'mains',
    blocking: true,
    appliesTo: (survey) =>
      survey.loads.geyser.present === true || survey.loads.pump.present === true,
  },
  {
    id: 'pump-interlocks',
    section: 'Safety',
    label: 'Dry-run and overflow interlocks proven on the actual tank',
    detail:
      'With the sump low, command the pump and confirm the contactor stays open. The ' +
      'interlock refuses; the command is still accepted.',
    needs: 'none',
    blocking: true,
    appliesTo: (survey) => survey.loads.pump.present === true,
  },
  {
    id: 'tank-sensor-range',
    section: 'Water',
    label: 'Tank sensor reads inside 20–400 cm at both extremes',
    detail:
      'Full and empty. Outside that range every derived value goes unavailable together, ' +
      'which is correct and must not surprise anybody later.',
    needs: 'none',
    blocking: true,
    appliesTo: (survey) => survey.water.overheadLitres !== null,
  },
  {
    id: 'signal-at-each-node',
    section: 'Network',
    label: 'A settled RSSI reading recorded at every fitted node, cover on',
    detail:
      'Three readings, ten seconds settled, worst recorded, and the plate back on. This ' +
      'is the number the first support call will be judged against.',
    needs: 'none',
    blocking: true,
    appliesTo: null,
  },
  {
    id: 'hub-sees-devices',
    section: 'Network',
    label: 'The hub lists every node as connected',
    detail:
      'Needs the hub powered and on the house network. If the router is not ready, defer ' +
      'this — nothing else on the list depends on it.',
    needs: 'hub',
    blocking: true,
    appliesTo: null,
  },
  {
    id: 'presence-tuning',
    section: 'Presence',
    label: 'Each presence node tuned for its room',
    detail:
      '20–30 minutes per room. Where the far wall is thin and somebody lives behind it, ' +
      'limit the range short of the wall.',
    needs: 'hub',
    blocking: false,
    appliesTo: (survey) => survey.rooms.length > 0,
  },
  {
    id: 'ir-learned',
    section: 'Climate',
    label: 'AC responds to an app command from the node position',
    detail:
      'IR is one-way. If the circuit is not metered there is no retry and no diagnosis; ' +
      'note it on the handover.',
    needs: 'hub',
    blocking: false,
    appliesTo: (survey) => survey.loads.acs.length > 0,
  },
  {
    id: 'site-registered',
    section: 'Cloud',
    label: 'Site registered for remote access and alerts',
    detail:
      'Needs the internet. Defer it: the house works completely without it, and the ' +
      'customer only loses remote access until you do it.',
    needs: 'cloud',
    blocking: false,
    appliesTo: null,
  },
  {
    id: 'customer-app-paired',
    section: 'Handover',
    label: "The customer's own phone is paired and has switched something",
    detail: 'They do it, not you. A handover where the customer never touched it is not one.',
    needs: 'hub',
    blocking: true,
    appliesTo: null,
  },
  {
    id: 'expectations-said',
    section: 'Handover',
    label: 'Every applicable expectation in §18 said out loud',
    detail: 'Tick them on the sign-off screen as you say them.',
    needs: 'none',
    blocking: true,
    appliesTo: null,
  },
];

export interface ChecklistState {
  /** Item id → when it was ticked, epoch ms. */
  readonly done: Readonly<Record<string, number>>;
  /** Item id → why it is being left for later. Only for hub/cloud items. */
  readonly deferred: Readonly<Record<string, string>>;
}

export const EMPTY_CHECKLIST: ChecklistState = { done: {}, deferred: {} };

export interface ChecklistRow {
  readonly item: ChecklistItem;
  readonly done: boolean;
  readonly doneAt: number | null;
  readonly deferred: boolean;
  readonly deferralReason: string | null;
  /** Can this be done right now, with what is reachable? */
  readonly doableNow: boolean;
  /** Shown on the row when it cannot be done now. Never a bare "unavailable". */
  readonly whyNotNow: string | null;
}

export interface Reachability {
  readonly hub: boolean;
  readonly cloud: boolean;
  readonly mains: boolean;
}

export function checklistFor(
  survey: Survey,
  state: ChecklistState,
  reachability: Reachability,
): readonly ChecklistRow[] {
  return CHECKLIST.filter(
    (item) => item.appliesTo === null || item.appliesTo(survey),
  ).map((item) => {
    const doneAt = state.done[item.id] ?? null;
    const deferralReason = state.deferred[item.id] ?? null;
    const doableNow =
      item.needs === 'none' ||
      (item.needs === 'hub' && reachability.hub) ||
      (item.needs === 'cloud' && reachability.cloud) ||
      (item.needs === 'mains' && reachability.mains);
    return {
      item,
      done: doneAt !== null,
      doneAt,
      deferred: deferralReason !== null,
      deferralReason,
      doableNow,
      whyNotNow: doableNow ? null : whyNot(item.needs),
    };
  });
}

function whyNot(needs: Dependency): string {
  switch (needs) {
    case 'hub':
      return (
        'The hub is not reachable from this phone yet. This step can be left for later ' +
        'and does not block anything else on the list.'
      );
    case 'cloud':
      return (
        'There is no internet here yet. This step can be left for later — the house ' +
        'works completely without it; only remote access waits.'
      );
    case 'mains':
      return 'The supply is off. Do this when it is back on.';
    case 'none':
    default:
      return '';
  }
}

export interface ChecklistProgress {
  readonly rows: readonly ChecklistRow[];
  readonly total: number;
  readonly done: number;
  /** Blocking items neither done nor legitimately deferred. */
  readonly blockers: readonly ChecklistRow[];
  /** Items parked for later, which the handover note must list. */
  readonly deferred: readonly ChecklistRow[];
  readonly complete: boolean;
}

/**
 * What still stands between here and a signature.
 *
 * A **blocking** item may not be deferred away: deferring "the customer's phone
 * is paired" would let a job be signed off that has not been handed over. Only
 * non-blocking items can be parked, and the sign-off document lists them so the
 * customer knows what is still owed.
 */
export function checklistProgress(
  survey: Survey,
  state: ChecklistState,
  reachability: Reachability,
): ChecklistProgress {
  const rows = checklistFor(survey, state, reachability);
  const blockers = rows.filter((row) => row.item.blocking && !row.done);
  const deferred = rows.filter((row) => row.deferred && !row.done);
  return {
    rows,
    total: rows.length,
    done: rows.filter((row) => row.done).length,
    blockers,
    deferred,
    complete: blockers.length === 0,
  };
}

export function tick(state: ChecklistState, id: string, at: number): ChecklistState {
  return { done: { ...state.done, [id]: at }, deferred: omit(state.deferred, id) };
}

export function untick(state: ChecklistState, id: string): ChecklistState {
  return { done: omit(state.done, id), deferred: state.deferred };
}

/**
 * Park an item for later.
 *
 * Refuses on a blocking item, and refuses without a reason. The reason is
 * printed on the handover sheet the customer keeps, so "later" has a witness.
 */
export function defer(state: ChecklistState, id: string, reason: string): ChecklistState {
  const item = CHECKLIST.find((candidate) => candidate.id === id);
  if (item === undefined) {
    throw new Error(`no checklist item ${id}`);
  }
  if (item.blocking) {
    throw new Error(
      `"${item.label}" cannot be left for later. It is one of the checks that stops a ` +
        'job being handed over half done.',
    );
  }
  if (reason.trim().length === 0) {
    throw new Error('say why it is being left for later. It goes on the customer’s copy.');
  }
  return { done: state.done, deferred: { ...state.deferred, [id]: reason.trim() } };
}

function omit<T>(record: Readonly<Record<string, T>>, key: string): Record<string, T> {
  const copy: Record<string, T> = { ...record };
  delete copy[key];
  return copy;
}
