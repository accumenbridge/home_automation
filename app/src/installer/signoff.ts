/**
 * §19 — customer sign-off, and the gate in front of it.
 *
 * A signature is the moment a job stops being ours and starts being theirs, so
 * the only interesting question is what must be true before one can be taken.
 * The answer, in order of how expensive the omission is:
 *
 * 1. **Every safety finding has been told to the customer, out loud.** The
 *    sheet has a "customer told?" column and this is where it earns its place.
 *    A signed handover that conceals a non-tripping RCCB is worse than no
 *    handover.
 * 2. **Every applicable expectation in §18 has been said.** These are the
 *    sentences that turn "the light did not come on" from a fault into a
 *    feature the customer already knew about.
 * 3. **Every blocking commissioning check is done.** Not deferred — done.
 * 4. **Every mandatory photograph exists on the phone.** Not uploaded. The
 *    handover cannot wait for a router.
 *
 * Sign-off works **entirely offline**. The signature, the hash and the customer
 * copy are produced on the phone; the upload is an outbox item like any other.
 * An installer who cannot hand over because a shop's WiFi is down is an
 * installer making a second visit for nothing.
 */

import { checklistProgress, type ChecklistState, type Reachability } from './checklist';
import { missingPhotos } from './photos';
import { contentHash } from './survey';
import type { Signature, SignOff, Survey } from './types';

export interface SignOffBlocker {
  readonly id: string;
  readonly what: string;
  readonly fix: string;
}

export interface SignOffReadiness {
  readonly ok: boolean;
  readonly blockers: readonly SignOffBlocker[];
  /** Non-blocking items parked for later. They go on the customer's copy. */
  readonly deferred: readonly { id: string; label: string; reason: string }[];
}

export function readiness(
  survey: Survey,
  checklist: ChecklistState,
  reachability: Reachability,
): SignOffReadiness {
  const blockers: SignOffBlocker[] = [];

  for (const finding of survey.findings) {
    if (finding.severity === 'safety' && !finding.customerTold) {
      blockers.push({
        id: `finding-${finding.id}`,
        what: `A safety finding has not been told to the customer: ${finding.text}`,
        fix: 'Say it out loud, then tick "customer told" on the finding.',
      });
    }
    if (finding.severity === 'safety' && finding.photoNumbers.length === 0) {
      blockers.push({
        id: `finding-photo-${finding.id}`,
        what: `A safety finding has no photograph: ${finding.text}`,
        fix: 'Photograph it. A finding without a photograph gets argued about.',
      });
    }
  }

  for (const expectation of survey.expectations) {
    if (expectation.applicable && !expectation.said) {
      blockers.push({
        id: `expectation-${expectation.id}`,
        what: `Not yet said out loud: ${expectation.text}`,
        fix: 'Say it, then tick it. Every one of these is a support call that has happened.',
      });
    }
  }

  const progress = checklistProgress(survey, checklist, reachability);
  for (const row of progress.blockers) {
    blockers.push({
      id: `check-${row.item.id}`,
      what: `Commissioning check not done: ${row.item.label}`,
      fix: row.doableNow
        ? row.item.detail
        : `${row.whyNotNow ?? ''} This one blocks handover, so it has to be done before you leave.`,
    });
  }

  for (const missing of missingPhotos(survey)) {
    blockers.push({
      id: `photo-${missing.requirement.number}`,
      what: `Photograph ${missing.requirement.number} (${missing.requirement.what}) — ${missing.taken} of ${missing.needed} taken`,
      fix: missing.requirement.why,
    });
  }

  if (survey.header.customerName === null) {
    blockers.push({
      id: 'customer-name',
      what: 'No customer name on the sheet.',
      fix: 'Fill in §0 before asking anybody to sign it.',
    });
  }

  return {
    ok: blockers.length === 0,
    blockers,
    deferred: progress.deferred.map((row) => ({
      id: row.item.id,
      label: row.item.label,
      reason: row.deferralReason ?? '',
    })),
  };
}

export class SignOffRefused extends Error {
  readonly blockers: readonly SignOffBlocker[];

  constructor(blockers: readonly SignOffBlocker[]) {
    super(
      `sign-off refused: ${blockers.length} thing(s) outstanding. ` +
        blockers.map((blocker) => blocker.what).join(' | '),
    );
    this.name = 'SignOffRefused';
    this.blockers = blockers;
  }
}

export interface SignOffInput {
  readonly surveyor: Signature;
  readonly customer: Signature;
  readonly quoteReference: string | null;
  readonly targetInstallDate: string | null;
  readonly at: number;
}

/**
 * Take the sign-off.
 *
 * Refuses rather than warns. A warning at this point is a warning nobody reads:
 * the customer is standing there with a pen, and every incentive is to press
 * on. The refusal is the only thing that makes the checklist real.
 */
export function signOff(
  survey: Survey,
  checklist: ChecklistState,
  reachability: Reachability,
  input: SignOffInput,
): Survey {
  const state = readiness(survey, checklist, reachability);
  if (!state.ok) {
    throw new SignOffRefused(state.blockers);
  }
  assertSignature(input.surveyor, 'surveyor');
  assertSignature(input.customer, 'customer');

  const record: SignOff = {
    surveyor: input.surveyor,
    customer: input.customer,
    quoteReference: input.quoteReference,
    targetInstallDate: input.targetInstallDate,
    contentHash: contentHash(survey),
    at: input.at,
  };
  return { ...survey, signOff: record, revision: survey.revision + 1, updatedAt: input.at };
}

/**
 * Has the survey been edited since it was signed?
 *
 * The office runs this on receipt. A mismatch is not necessarily fraud — a
 * surveyor who remembered a detail in the van and typed it in is the common
 * case — but it means the document the customer signed is not the document that
 * arrived, and that has to be visible rather than inferred.
 */
export function editedAfterSigning(survey: Survey): boolean {
  if (survey.signOff === null) {
    return false;
  }
  return contentHash(survey) !== survey.signOff.contentHash;
}

function assertSignature(signature: Signature, who: string): void {
  if (signature.name.trim().length === 0) {
    throw new Error(`the ${who} signature has no name against it`);
  }
  const points = signature.strokes.reduce((total, stroke) => total + stroke.length, 0);
  if (signature.strokes.length === 0 || points < 8) {
    throw new Error(
      `the ${who} signature is ${points} point(s) long. That is a tap, not a signature; ` +
        'ask them to sign again.',
    );
  }
  for (const stroke of signature.strokes) {
    for (const [x, y] of stroke) {
      if (!Number.isFinite(x) || !Number.isFinite(y) || x < 0 || x > 1 || y < 0 || y > 1) {
        throw new Error(
          `the ${who} signature has a point outside the capture box. Points are ` +
            'normalised 0..1 so the signature renders at any size.',
        );
      }
    }
  }
}

/**
 * The customer's copy, as plain text.
 *
 * Deliberately text and not a PDF: it has to be producible on a phone with no
 * network and readable in a WhatsApp message, which is how it actually reaches
 * most customers in this market.
 */
export function handoverNote(survey: Survey, state: SignOffReadiness): string {
  const lines: string[] = [];
  lines.push(`Veyviz — handover for ${survey.header.customerName ?? 'this site'}`);
  lines.push(`Job ${survey.jobId}`);
  if (survey.signOff !== null) {
    lines.push(`Signed ${new Date(survey.signOff.at).toISOString().slice(0, 10)}`);
    lines.push(`Document reference ${survey.signOff.contentHash}`);
  }
  lines.push('');
  lines.push('What was said, and what it means:');
  for (const expectation of survey.expectations.filter((entry) => entry.applicable)) {
    lines.push(`- ${expectation.text}`);
  }
  const safety = survey.findings.filter((finding) => finding.severity === 'safety');
  if (safety.length > 0) {
    lines.push('');
    lines.push('Safety findings raised with you today:');
    for (const finding of safety) {
      lines.push(`- ${finding.text}`);
      if (finding.action !== null) {
        lines.push(`  What we recommend: ${finding.action}`);
      }
    }
  }
  if (state.deferred.length > 0) {
    lines.push('');
    lines.push('Still to do, and why it is waiting:');
    for (const item of state.deferred) {
      lines.push(`- ${item.label} — ${item.reason}`);
    }
  }
  return lines.join('\n');
}
