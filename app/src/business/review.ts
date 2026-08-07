/**
 * The review workflow.
 *
 * An incident feed with no workflow is a feed nobody reads twice. The rule this
 * module enforces is that every incident ends up either **confirmed** (this was
 * a loss, here is the rupee figure, in the report) or **dismissed** (this was
 * not, here is why) — and that both of those carry a person's name and a note.
 *
 * WHY A DISMISSAL NEEDS A REASON AND A CONFIRMATION DOES NOT
 * ---------------------------------------------------------
 * A confirmation is an accusation, and it is already fully evidenced: the clip,
 * the basket, the counts. A dismissal is the opposite — it is the claim that
 * the machine was wrong, and it is the only signal that ever reaches the people
 * tuning the rules. A dismissal with no reason is a datum that cannot improve
 * anything, and a feed that accepts them fills up with them.
 *
 * WHY `confirmedRupees` IS FROZEN AT CONFIRMATION
 * -----------------------------------------------
 * The POS export is re-imported when a till is reconciled at end of day, and
 * that can change a basket's prices after a manager has already actioned the
 * incident. If the reported loss moved underneath them, the weekly total would
 * not reconcile with the sum of what anybody actually approved. So the rupee
 * figure is copied at the moment of confirmation and never recomputed.
 */

import type { Incident, IncidentStatus, ReviewAction, ReviewEntry } from './types';

/** Which actions are legal from which state. The whole state machine. */
const TRANSITIONS: Readonly<Record<IncidentStatus, Readonly<Record<string, IncidentStatus>>>> =
  {
    new: { claim: 'in_review', confirm: 'confirmed', dismiss: 'dismissed', escalate: 'escalated' },
    in_review: { confirm: 'confirmed', dismiss: 'dismissed', escalate: 'escalated' },
    escalated: { confirm: 'confirmed', dismiss: 'dismissed', claim: 'in_review' },
    confirmed: { reopen: 'in_review' },
    dismissed: { reopen: 'in_review' },
  };

export class ReviewRejected extends Error {
  readonly action: ReviewAction;
  readonly status: IncidentStatus;

  constructor(action: ReviewAction, status: IncidentStatus, message: string) {
    super(message);
    this.name = 'ReviewRejected';
    this.action = action;
    this.status = status;
  }
}

export interface ReviewRequest {
  readonly action: ReviewAction;
  /** Who did it. A user id or a name; never blank. */
  readonly actor: string;
  readonly note?: string | null;
  /** Epoch ms. Injected, never read from the host clock in here. */
  readonly at: number;
}

/** Minimum characters in a dismissal note. Short enough to be honest about. */
export const MIN_DISMISSAL_NOTE = 8;

export function canApply(incident: Incident, action: ReviewAction): boolean {
  return TRANSITIONS[incident.status]?.[action] !== undefined;
}

/** Every action legal right now, in the order a screen should show them. */
export function availableActions(incident: Incident): readonly ReviewAction[] {
  const order: readonly ReviewAction[] = ['claim', 'confirm', 'dismiss', 'escalate', 'reopen'];
  return order.filter((action) => canApply(incident, action));
}

/**
 * Apply a review action, returning a new incident.
 *
 * Pure. The caller persists the result and enqueues the same request for the
 * cloud; nothing here reaches a network, so a manager on a shop floor with two
 * bars of signal sees the state change immediately and the sync catches up.
 */
export function applyReview(incident: Incident, request: ReviewRequest): Incident {
  const next = TRANSITIONS[incident.status]?.[request.action];
  if (next === undefined) {
    throw new ReviewRejected(
      request.action,
      incident.status,
      `cannot ${request.action} an incident that is ${incident.status}`,
    );
  }
  const actor = request.actor.trim();
  if (actor.length === 0) {
    throw new ReviewRejected(
      request.action,
      incident.status,
      'a review action must name the person who took it',
    );
  }
  const note = (request.note ?? '').trim();
  if (request.action === 'dismiss' && note.length < MIN_DISMISSAL_NOTE) {
    throw new ReviewRejected(
      request.action,
      incident.status,
      `a dismissal needs a reason of at least ${MIN_DISMISSAL_NOTE} characters. ` +
        'It is the only signal that ever reaches the people tuning the rules.',
    );
  }
  if (request.action === 'reopen' && note.length < MIN_DISMISSAL_NOTE) {
    throw new ReviewRejected(
      request.action,
      incident.status,
      'reopening reverses a decision somebody already made. Say why.',
    );
  }

  const entry: ReviewEntry = {
    at: request.at,
    actor,
    action: request.action,
    note: note.length > 0 ? note : null,
    fromStatus: incident.status,
    toStatus: next,
  };

  return {
    ...incident,
    status: next,
    // Frozen on the way in, cleared on the way back out: a reopened incident
    // has no approved figure until somebody approves it again.
    confirmedRupees:
      request.action === 'confirm'
        ? incident.rupees
        : request.action === 'reopen'
          ? null
          : incident.confirmedRupees,
    review: [...incident.review, entry],
  };
}

/** Who currently owns this incident, or `null` if nobody has claimed it. */
export function ownerOf(incident: Incident): string | null {
  for (let i = incident.review.length - 1; i >= 0; i -= 1) {
    const entry = incident.review[i];
    if (entry !== undefined && (entry.action === 'claim' || entry.action === 'escalate')) {
      return entry.actor;
    }
  }
  return null;
}

/** How long an incident sat before somebody decided, in ms. `null` if open. */
export function timeToDecisionMs(incident: Incident): number | null {
  const decision = incident.review.find(
    (entry) => entry.toStatus === 'confirmed' || entry.toStatus === 'dismissed',
  );
  return decision === undefined ? null : Math.max(0, decision.at - incident.at);
}

/** True when the incident still needs a person. Drives the badge count. */
export function isOpen(incident: Incident): boolean {
  return incident.status === 'new' || incident.status === 'in_review' || incident.status === 'escalated';
}
