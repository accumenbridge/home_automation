/**
 * §18 — the things that must be said out loud before anyone signs.
 *
 * Every line here is a support ticket that has already happened, and the
 * ticking is not paperwork: the sheet's instruction is "tick when said out
 * loud", and `signoff.ts` refuses a customer signature while an applicable line
 * is unticked. A customer who was never told that their wall switches become
 * toggle switches will call it a fault, and they will be right to.
 *
 * `appliesTo` decides whether a line is required for this particular job.
 * Telling a customer with no inverter about modified-sine behaviour is noise,
 * and a checklist full of noise is a checklist that gets ticked without being
 * read — which is exactly the failure it exists to prevent.
 */

import type { Survey } from './types';

export interface ExpectationDefinition {
  readonly id: string;
  readonly text: string;
  /** Why this line exists. Shown to the surveyor if they tap the line. */
  readonly because: string;
  /** `null` means it always applies. */
  readonly appliesTo: ((survey: Survey) => boolean) | null;
}

export const EXPECTATIONS: readonly ExpectationDefinition[] = [
  {
    id: 'wall-switch-works-offline',
    text:
      'Wall switches keep working with the internet down, the hub off and the cloud ' +
      'unreachable. The reflex is on the device itself.',
    because:
      'It is the product promise, and it is the first thing a customer tests when ' +
      'something else breaks.',
    appliesTo: null,
  },
  {
    id: 'switches-become-toggle',
    text:
      'Wall switches become toggle switches: the rocker position stops matching the ' +
      'load once the app has been used.',
    because:
      'Every household notices this within a day, and a household that was not warned ' +
      'reports it as a fault.',
    appliesTo: null,
  },
  {
    id: 'triple-flip-hold',
    text:
      'Flipping a switch three times within three seconds puts that light under manual ' +
      'hold for two hours, and automation leaves it alone.',
    because: 'It is the escape hatch, and an escape hatch nobody knows about is not one.',
    appliesTo: null,
  },
  {
    id: 'geyser-pump-fail-open',
    text:
      'The geyser and the pump always come back OFF after a power cut. They will never ' +
      're-energise themselves, and this cannot be configured away.',
    because:
      'It is rule 5 in docs/architecture.md, it is a safety decision, and a customer ' +
      'who expected the geyser to resume will otherwise ask for it to be "fixed".',
    appliesTo: (survey) =>
      survey.loads.geyser.present === true || survey.loads.pump.present === true,
  },
  {
    id: 'modified-sine-unavailable',
    text:
      'On a modified-sine inverter, power and energy figures show as unavailable during ' +
      'an outage. Current and control still work.',
    because:
      'The BL0940 cannot measure RMS voltage off a chopped square wave, so the firmware ' +
      'publishes unavailable rather than a wrong rupee figure.',
    appliesTo: (survey) =>
      survey.inverter.present === true &&
      (survey.inverter.waveform === 'modified_sine' || survey.inverter.waveform === 'unknown'),
  },
  {
    id: 'mmwave-tuning',
    text:
      'mmWave presence needs 20–30 minutes of tuning per room at commissioning, and a ' +
      'follow-up visit is normal where a room has a thin partition.',
    because:
      'Under-promising the tuning time is how a commissioning visit overruns and the ' +
      'next job starts late.',
    appliesTo: (survey) => survey.rooms.length > 0,
  },
  {
    id: 'ir-one-way',
    text:
      'IR control of an AC is one-way. If the line of sight is blocked the command is ' +
      'lost silently, and Veyviz retries by watching the power draw.',
    because:
      'Without metering on the AC circuit there is no retry and no diagnosis, and the ' +
      'customer must know that before they pay for AC control.',
    appliesTo: (survey) => survey.loads.acs.length > 0,
  },
  {
    id: 'cloud-not-on-control-path',
    text:
      'The cloud is for remote access, alerts and backup only. Control never traverses ' +
      'the cloud.',
    because:
      'It is the architectural promise the whole system is built on, and it is the ' +
      'answer to "will it still work if your company disappears".',
    appliesTo: null,
  },
  {
    id: 'tank-sensor-limits',
    text:
      'The tank sensor cannot read closer than 20 cm or further than 400 cm. Outside ' +
      'that it reports unknown rather than guessing a level.',
    because:
      'A guessed level starts a pump against a full tank. Saying so now prevents an ' +
      '"it says unknown" call later.',
    appliesTo: (survey) => survey.water.overheadLitres !== null,
  },
  {
    id: 'clips-stay-on-site',
    text:
      'Camera clips stay on the box in the shop. Nothing is uploaded, and a clip can ' +
      'only be played from a phone on the shop network.',
    because:
      'It is the privacy promise for edge vision, and it also explains why a clip will ' +
      'not open from home.',
    appliesTo: (survey) => survey.cameras.length > 0,
  },
];

/** The lines this job actually has to cover. */
export function applicableExpectations(survey: Survey): readonly ExpectationDefinition[] {
  return EXPECTATIONS.filter(
    (expectation) => expectation.appliesTo === null || expectation.appliesTo(survey),
  );
}

/**
 * Refresh the survey's expectation list against the site as it now stands.
 *
 * Called whenever a section changes: adding an AC makes the IR line applicable,
 * and answering "no inverter" makes the modified-sine line disappear. Ticks
 * already made are preserved.
 */
export function reconcileExpectations(survey: Survey): Survey {
  const applicable = new Set(applicableExpectations(survey).map((entry) => entry.id));
  const bySaid = new Map(survey.expectations.map((entry) => [entry.id, entry.said]));
  return {
    ...survey,
    expectations: EXPECTATIONS.map((definition) => ({
      id: definition.id,
      text: definition.text,
      said: bySaid.get(definition.id) ?? false,
      applicable: applicable.has(definition.id),
    })),
  };
}
