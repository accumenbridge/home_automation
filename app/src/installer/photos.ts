/**
 * §15 — the mandatory photographs, and why each one is mandatory.
 *
 * The paper sheet lists twenty-four photographs and, for each, the specific
 * question it answers later "by someone who is not standing in the house". That
 * column is reproduced here verbatim in spirit, because a photograph checklist
 * without it is a chore, and a chore gets half done.
 *
 * The naming convention is the sheet's: `<job-id>_<number>_<short-name>.jpg`.
 * It is enforced by {@link photoFilename} rather than left to a surveyor typing
 * on a phone in daylight.
 *
 * Photographs live on the phone until there is a link. Nothing here uploads;
 * `outbox.ts` carries the upload, and a survey can be completed and signed with
 * every photograph still local.
 */

import type { PhotoRecord, Survey } from './types';

export interface PhotoRequirement {
  readonly number: number;
  readonly shortName: string;
  readonly what: string;
  /** The sheet's "why it matters later" column. Shown on the capture screen. */
  readonly why: string;
  /** `null` means always required. */
  readonly appliesTo: ((survey: Survey) => boolean) | null;
  /** One per switch board / AC / room, rather than one per job. */
  readonly perItem: 'board' | 'ac' | 'room' | null;
}

const hasProduct = (survey: Survey, product: string): boolean =>
  survey.header.products.includes(product as never);

export const PHOTO_REQUIREMENTS: readonly PhotoRequirement[] = [
  {
    number: 1,
    shortName: 'db-cover-on',
    what: 'DB with the cover on, from 1 m back',
    why: 'Establishes the model and mounting position, and lets the office check the free-width claim against reality.',
    appliesTo: null,
    perItem: null,
  },
  {
    number: 2,
    shortName: 'db-cover-off',
    what: 'DB with the cover off, whole board in frame',
    why: 'The single most-referenced photo on any job: way count, free DIN width, busbar type and cable discipline, before anyone travels with a contactor.',
    appliesTo: null,
    perItem: null,
  },
  {
    number: 3,
    shortName: 'mcb-ratings',
    what: 'Close-up of the MCB ratings and existing labels, readable',
    why: 'The §2.1 way schedule is typed up from this. Stops a contactor being sized off a mis-remembered rating.',
    appliesTo: null,
    perItem: null,
  },
  {
    number: 4,
    shortName: 'incomer-rccb',
    what: 'Incomer, main switch and RCCB',
    why: 'Confirms the RCCB rating and whether the Veyviz supply can sit downstream of it.',
    appliesTo: null,
    perItem: null,
  },
  {
    number: 5,
    shortName: 'energy-meter',
    what: 'Energy meter with the consumer number readable',
    why: 'Ties the install to the KSEB account for tariff and billing features.',
    appliesTo: null,
    perItem: null,
  },
  {
    number: 6,
    shortName: 'earth-bar',
    what: 'Earth bar and neutral bar, close-up',
    why: 'Settles the borrowed-neutral and earthing arguments. If N–E was above 5 V, this photo is the evidence.',
    appliesTo: null,
    perItem: null,
  },
  {
    number: 7,
    shortName: 'inverter-nameplate',
    what: 'Inverter nameplate, model number readable',
    why: 'The waveform question is answered from this by the office when the site call was inconclusive. Not the front panel — the nameplate.',
    appliesTo: (survey) => survey.inverter.present === true,
    perItem: null,
  },
  {
    number: 8,
    shortName: 'changeover-wiring',
    what: 'Inverter changeover wiring, cover off',
    why: 'Shows single-pole vs double-pole, which decides how the grid-side sense is referenced.',
    appliesTo: (survey) => survey.inverter.present === true,
    perItem: null,
  },
  {
    number: 9,
    shortName: 'battery-bank',
    what: 'Battery bank with the date sticker if any',
    why: 'Sets the backup-time expectation the customer will be quoted.',
    appliesTo: (survey) => survey.inverter.present === true,
    perItem: null,
  },
  {
    number: 10,
    shortName: 'board-plate-on',
    what: 'Each switch board, plate on, with the room visible',
    why: 'Establishes the plate range for the replacement plate and the aesthetic the customer expects.',
    appliesTo: null,
    perItem: 'board',
  },
  {
    number: 11,
    shortName: 'board-plate-off',
    what: 'Each switch board, plate off, box interior with a tape measure showing depth',
    why: 'Proves depth ≥ 25 mm and shows whether neutral is present. This is the photo that stops a module arriving that will not fit.',
    appliesTo: null,
    perItem: 'board',
  },
  {
    number: 12,
    shortName: 'geyser',
    what: 'Geyser and its isolator switch',
    why: 'Confirms rating, tank size and whether an isolator already exists.',
    appliesTo: (survey) => survey.loads.geyser.present === true,
    perItem: null,
  },
  {
    number: 13,
    shortName: 'pump-starter',
    what: 'Pump, its starter, and the starter terminals',
    why: 'Decides whether the contactor goes at the DB or at the starter, and whether an existing auto-controller is in the way.',
    appliesTo: (survey) => survey.loads.pump.present === true,
    perItem: null,
  },
  {
    number: 14,
    shortName: 'source',
    what: 'Sump, well or source',
    why: 'Shows how the dry-run condition will actually present itself.',
    appliesTo: (survey) => survey.loads.pump.present === true,
    perItem: null,
  },
  {
    number: 15,
    shortName: 'tank',
    what: 'Overhead tank: outside, and lid open showing the inside',
    why: 'Confirms the ≥ 20 cm sensor offset, the mounting flat, and whether the inlet stream is under the proposed mount point.',
    appliesTo: (survey) => survey.water.overheadLitres !== null,
    perItem: null,
  },
  {
    number: 16,
    shortName: 'ac-indoor',
    what: 'Each AC indoor unit with its nameplate',
    why: 'The model number decides the IR protocol.',
    appliesTo: null,
    perItem: 'ac',
  },
  {
    number: 17,
    shortName: 'ac-remote',
    what: 'Each AC remote, front, buttons readable',
    why: 'The remote model number is a better protocol predictor than the AC brand.',
    appliesTo: null,
    perItem: 'ac',
  },
  {
    number: 18,
    shortName: 'boresight',
    what: 'The view from each proposed presence-node position, along its boresight',
    why: 'Lets the commissioning engineer see the fan, the curtain, the far wall and the doorway without revisiting.',
    appliesTo: null,
    perItem: 'room',
  },
  {
    number: 19,
    shortName: 'router',
    what: 'Router and its immediate surroundings',
    why: 'Confirms band, position and whether it is on the inverter rail.',
    appliesTo: null,
    perItem: null,
  },
  {
    number: 20,
    shortName: 'hub-position',
    what: 'Proposed hub position',
    why: 'Confirms socket, ventilation and cable route.',
    appliesTo: null,
    perItem: null,
  },
  {
    number: 21,
    shortName: 'gate-controller',
    what: 'Gate: barrier controller with the terminal strip readable',
    why: 'Decides whether dry-contact OPEN/CLOSE inputs exist, which is the whole feasibility question.',
    appliesTo: (survey) => survey.gate !== null,
    perItem: null,
  },
  {
    number: 22,
    shortName: 'gate-approach',
    what: 'Gate: the approach, from where the ANPR camera would sit',
    why: 'Shows plate angle, distance and night lighting.',
    appliesTo: (survey) => survey.gate !== null,
    perItem: null,
  },
  {
    number: 23,
    shortName: 'nvr',
    what: 'NVR front and rear, and the switch it plugs into',
    why: 'Confirms free channels and LAN topology.',
    appliesTo: (survey) => hasProduct(survey, 'business') || survey.cameras.length > 0,
    perItem: null,
  },
  {
    number: 24,
    shortName: 'finding',
    what: 'Anything flagged as a finding in §16',
    why: 'A finding without a photograph gets argued about. A finding with one gets fixed.',
    appliesTo: (survey) => survey.findings.length > 0,
    perItem: null,
  },
];

/** `<job-id>_<number>_<short-name>.jpg`, exactly as the sheet mandates. */
export function photoFilename(
  jobId: string,
  number: number,
  shortName: string,
  index = 0,
): string {
  const safeJob = jobId.replace(/[^A-Za-z0-9-]/g, '-');
  const safeName = shortName.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
  const suffix = index > 0 ? `-${index + 1}` : '';
  return `${safeJob}_${String(number).padStart(2, '0')}_${safeName}${suffix}.jpg`;
}

export interface PhotoStatus {
  readonly requirement: PhotoRequirement;
  /** How many are needed: 1, or one per board / AC / room. */
  readonly needed: number;
  readonly taken: number;
  readonly satisfied: boolean;
  readonly photos: readonly PhotoRecord[];
}

/** What is still missing, and how many of each. */
export function photoStatus(survey: Survey): readonly PhotoStatus[] {
  return PHOTO_REQUIREMENTS.filter(
    (requirement) => requirement.appliesTo === null || requirement.appliesTo(survey),
  ).map((requirement) => {
    const needed =
      requirement.perItem === 'board'
        ? survey.boards.length
        : requirement.perItem === 'ac'
          ? survey.loads.acs.length
          : requirement.perItem === 'room'
            ? survey.rooms.length
            : 1;
    const photos = survey.photos.filter((photo) => photo.number === requirement.number);
    return {
      requirement,
      needed,
      taken: photos.length,
      satisfied: photos.length >= needed,
      photos,
    };
  });
}

/** The mandatory shots not yet taken. Blocks sign-off. */
export function missingPhotos(survey: Survey): readonly PhotoStatus[] {
  return photoStatus(survey).filter((status) => !status.satisfied);
}

/** Photographs sitting on the phone waiting for a link. Never blocks anything. */
export function pendingUploads(survey: Survey): readonly PhotoRecord[] {
  return survey.photos.filter((photo) => !photo.uploaded);
}

/** Record a capture. The file is already on the phone; this is the index entry. */
export function recordPhoto(
  survey: Survey,
  input: {
    readonly number: number;
    readonly localUri: string;
    readonly takenAt: number;
    readonly caption?: string | null;
    readonly findingId?: string | null;
  },
): PhotoRecord {
  const requirement = PHOTO_REQUIREMENTS.find((entry) => entry.number === input.number);
  if (requirement === undefined) {
    throw new Error(
      `photograph ${input.number} is not on the §15 list. The list is the list; adding ` +
        'shots outside it means the office is looking for something that is not there.',
    );
  }
  const already = survey.photos.filter((photo) => photo.number === input.number).length;
  return {
    number: input.number,
    shortName: requirement.shortName,
    filename: photoFilename(survey.jobId, input.number, requirement.shortName, already),
    localUri: input.localUri,
    takenAt: input.takenAt,
    caption: input.caption ?? null,
    findingId: input.findingId ?? null,
    uploaded: false,
  };
}
