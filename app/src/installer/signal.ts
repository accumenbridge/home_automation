/**
 * §7.1 — the signal-strength survey, with the sheet's thresholds enforced.
 *
 * The paper sheet gives three numbers and a method, and both halves matter:
 *
 * * **The thresholds.** ≥ −67 dBm passes, −68 to −75 is marginal, below −75
 *   fails. They are not decoration: a node at −72 dBm works on the day of the
 *   install and drops during rain and when the microwave runs, which produces a
 *   support call three weeks later that nobody connects to the survey.
 * * **The method.** Hold the phone where the node will actually be, wait ten
 *   seconds for the reading to settle, take three readings and record the
 *   *worst*. Then take a second reading with the DB cover on or the plate back,
 *   because metal costs 15 to 25 dB and the node lives behind it.
 *
 * A screen that accepted one optimistic number would produce a survey that
 * passes and an install that does not, so {@link summarise} refuses to give a
 * verdict until the method has been followed and says which part is missing.
 */

import type { SignalReading, SignalVerdict } from './types';

export const PASS_DBM = -67;
export const MARGINAL_FLOOR_DBM = -75;
export const REQUIRED_SAMPLES = 3;
export const REQUIRED_SETTLE_SECONDS = 10;

/** The sheet's table, as a function. */
export function verdictFor(dbm: number): SignalVerdict {
  if (dbm >= PASS_DBM) {
    return 'pass';
  }
  if (dbm >= MARGINAL_FLOOR_DBM) {
    return 'marginal';
  }
  return 'fail';
}

/** What the sheet says to do about each verdict. Shown, not summarised away. */
export function remedyFor(verdict: SignalVerdict): string {
  switch (verdict) {
    case 'pass':
      return 'Proceed.';
    case 'marginal':
      return (
        'The node will work but will drop during rain and when the microwave runs. ' +
        'Quote a mesh node or an external antenna.'
      );
    case 'fail':
    default:
      return (
        'Do not install here. Quote an AP, a mesh node, or a C3-MINI-1U with an ' +
        'external antenna.'
      );
  }
}

export interface SignalSummary {
  readonly id: string;
  readonly location: string;
  /** Worst of the open readings, which is the one the sheet asks for. */
  readonly openWorstDbm: number | null;
  readonly coveredWorstDbm: number | null;
  /** The figure the verdict is taken from: covered when there is one. */
  readonly effectiveDbm: number | null;
  readonly verdict: SignalVerdict | null;
  readonly remedy: string | null;
  /** dB lost to the cover or the plate. `null` when there is no cover reading. */
  readonly coverPenaltyDb: number | null;
  /** Empty when the reading was taken properly. */
  readonly methodProblems: readonly string[];
  readonly usable: boolean;
}

/**
 * Judge one location.
 *
 * The verdict comes from the **covered** reading when one exists, because that
 * is the signal the node will actually have once the plate is back on. Judging
 * on the open reading is how a −64 dBm survey becomes a −82 dBm install.
 */
export function summarise(reading: SignalReading): SignalSummary {
  const problems: string[] = [];
  if (reading.openSamples.length < REQUIRED_SAMPLES) {
    problems.push(
      `only ${reading.openSamples.length} of ${REQUIRED_SAMPLES} readings taken`,
    );
  }
  if (reading.settleSeconds < REQUIRED_SETTLE_SECONDS) {
    problems.push(
      `the phone settled for ${reading.settleSeconds}s; the sheet asks for ` +
        `${REQUIRED_SETTLE_SECONDS}s before the first reading is kept`,
    );
  }
  if (reading.coveredSamples.length === 0) {
    problems.push(
      'no reading with the cover on or the plate back. Metal costs 15–25 dB and the ' +
        'node lives behind it.',
    );
  }

  const openWorst = worst(reading.openSamples);
  const coveredWorst = worst(reading.coveredSamples);
  const effective = coveredWorst ?? openWorst;
  const usable = problems.length === 0;

  return {
    id: reading.id,
    location: reading.location,
    openWorstDbm: openWorst,
    coveredWorstDbm: coveredWorst,
    effectiveDbm: effective,
    // A verdict from an unfollowed method is a verdict that will be wrong on
    // site, so none is offered until the method is followed.
    verdict: usable && effective !== null ? verdictFor(effective) : null,
    remedy: usable && effective !== null ? remedyFor(verdictFor(effective)) : null,
    coverPenaltyDb:
      openWorst !== null && coveredWorst !== null
        ? Math.round((openWorst - coveredWorst) * 10) / 10
        : null,
    methodProblems: problems,
    usable,
  };
}

/** Worst (most negative) sample, or `null` when there are none. */
export function worst(samples: readonly number[]): number | null {
  const valid = samples.filter((sample) => Number.isFinite(sample));
  if (valid.length === 0) {
    return null;
  }
  return valid.reduce((lowest, sample) => Math.min(lowest, sample), valid[0]!);
}

/** Add a sample to a reading, keeping the record append-only. */
export function addSample(
  reading: SignalReading,
  dbm: number,
  which: 'open' | 'covered',
  at: number,
): SignalReading {
  if (!Number.isFinite(dbm) || dbm > 0 || dbm < -120) {
    throw new Error(
      `${dbm} dBm is not a WiFi reading. RSSI is negative and lives between about ` +
        '-30 and -95; a positive number means the units are wrong.',
    );
  }
  return {
    ...reading,
    openSamples: which === 'open' ? [...reading.openSamples, dbm] : reading.openSamples,
    coveredSamples:
      which === 'covered' ? [...reading.coveredSamples, dbm] : reading.coveredSamples,
    at,
  };
}

/** The locations the sheet expects a reading at, given what is being installed. */
export function expectedLocations(options: {
  readonly boards: readonly string[];
  readonly presenceRooms: readonly string[];
  readonly hasDbModule: boolean;
  readonly hasTank: boolean;
  readonly hasGate: boolean;
  readonly hasPump: boolean;
}): readonly string[] {
  const locations: string[] = [];
  if (options.hasDbModule) {
    locations.push('DB (db_module)');
  }
  for (const board of options.boards) {
    locations.push(`${board} switch board`);
  }
  for (const room of options.presenceRooms) {
    locations.push(`${room} presence node`);
  }
  if (options.hasPump) {
    locations.push('Utility / pump room');
  }
  if (options.hasTank) {
    locations.push('Terrace (tank sensor cable end)');
  }
  if (options.hasGate) {
    locations.push('Gate / compound');
  }
  return locations;
}

export interface SignalSurveyStatus {
  readonly summaries: readonly SignalSummary[];
  /** Locations the sheet expects that have no reading yet. */
  readonly missing: readonly string[];
  readonly failing: readonly SignalSummary[];
  readonly marginal: readonly SignalSummary[];
  /** True when nothing is missing, nothing failed, and every method was followed. */
  readonly clear: boolean;
}

export function surveyStatus(
  readings: readonly SignalReading[],
  expected: readonly string[],
): SignalSurveyStatus {
  const summaries = readings.map(summarise);
  const covered = new Set(readings.map((reading) => reading.location.toLowerCase()));
  const missing = expected.filter((location) => !covered.has(location.toLowerCase()));
  const failing = summaries.filter((summary) => summary.verdict === 'fail');
  const marginal = summaries.filter((summary) => summary.verdict === 'marginal');
  return {
    summaries,
    missing,
    failing,
    marginal,
    clear:
      missing.length === 0 &&
      failing.length === 0 &&
      summaries.every((summary) => summary.usable),
  };
}
