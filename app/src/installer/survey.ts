/**
 * Making, editing and measuring a survey.
 *
 * A blank survey is a specific object, not `{}`: every field starts as `null`,
 * because `null` is "not answered yet" and the completeness check can see it,
 * whereas a missing key is indistinguishable from a key nobody thought of.
 *
 * Everything here is pure and synchronous. The survey lives on the phone, is
 * edited in a house with no internet, and is written to local storage after
 * every change (`storage.ts`). Nothing in this file knows a network exists.
 */

import { EXPECTATIONS } from './expectations';
import type {
  ExpectationTick,
  Finding,
  Product,
  Survey,
  UnknownNote,
} from './types';

export const UNKNOWN = 'UNKNOWN';

/** A fresh sheet for one job. */
export function blankSurvey(jobId: string, at: number): Survey {
  return {
    jobId,
    revision: 1,
    header: {
      surveyDate: null,
      surveyorName: null,
      surveyorId: null,
      customerName: null,
      siteAddress: null,
      district: null,
      siteContact: null,
      decisionMaker: null,
      ownerAbroad: null,
      ownerCountry: null,
      ownerUtcOffsetMinutes: null,
      keyholder: null,
      keyholderVisitFrequency: null,
      language: null,
      siteType: null,
      occupancy: null,
      products: [],
      statedProblem: null,
      buildingAgeYears: null,
      lastRewiringYear: null,
      underConstruction: null,
    },
    supply: {
      ksebConsumerNumber: null,
      tariff: null,
      phaseConfig: null,
      connectedLoadKw: null,
      meterType: null,
      mainSwitchAmps: null,
      incomingCableMm2: null,
      measuredLineNeutralVolts: null,
      measuredAtLocalTime: null,
      measuredNeutralEarthVolts: null,
      outagePattern: null,
      scheduledCutTime: null,
      solarKw: null,
      solarType: null,
      netMetering: null,
      circuitPhases: [],
    },
    db: {
      location: null,
      makeModel: null,
      enclosure: null,
      mounting: null,
      ipRating: null,
      totalWays: null,
      freeModules: null,
      hasSubBoard: null,
      subBoardLocation: null,
      rccbPresent: null,
      rccbAmps: null,
      rccbMilliamps: null,
      rccbTripsOnTest: null,
      rccbTestRefused: false,
      separateEarthBar: null,
      spareNeutralTerminals: null,
      busbar: null,
      coverAccess: null,
      antennaGlandSpace: null,
      ways: [],
      switchedCircuits: null,
    },
    earthing: {
      pitAccessible: null,
      pitCount: null,
      conductorDescription: null,
      neutralEarthVolts: null,
      socketTester: null,
      earthResistanceOhms: null,
      gateHasOwnRod: null,
    },
    inverter: {
      present: null,
      makeModel: null,
      ratingVa: null,
      waveform: null,
      waveformDeterminedBy: null,
      batteryType: null,
      batteryAh: null,
      batteryCount: null,
      batteryAgeYears: null,
      reportedBackupHours: null,
      changeover: null,
      changeoverSwitchesNeutral: null,
      backedCircuits: null,
      spareWayOnBackedRail: null,
      heavyLoadOnBackedRail: null,
    },
    loads: {
      geyser: {
        present: null,
        count: null,
        locations: null,
        ratingKw: null,
        tankLitres: null,
        type: null,
        dedicatedMcbWay: null,
        isolatorAtBathroom: null,
        currentControl: null,
        morningBathTime: null,
        eveningBathTime: null,
        complaint: null,
      },
      pump: {
        present: null,
        location: null,
        ratingHp: null,
        phase: null,
        starter: null,
        starterLocation: null,
        existingController: null,
        existingControllerDecision: null,
        customerInitials: null,
        dedicatedMcbWay: null,
        runsDryToday: null,
        complaint: null,
      },
      acs: [],
      other: [],
    },
    water: {
      overheadLitres: null,
      tankMaterial: null,
      tankInternalHeightCm: null,
      sensorToMaxWaterCm: null,
      sensorToBottomCm: null,
      lidOpenableWithFlatMount: null,
      inletPosition: null,
      ladderAccess: null,
      cableRouteM: null,
      existingFloatSwitch: null,
      source: null,
      sumpLitres: null,
      kwaSchedule: null,
      observedFillMinutes: null,
      dailyConsumptionLitres: null,
      sourceRunsDry: null,
    },
    network: {
      isp: null,
      planDownMbps: null,
      planUpMbps: null,
      measuredUpMbps: null,
      routerMakeModel: null,
      routerLocation: null,
      band24: null,
      band5: null,
      separate24Ssid: null,
      channel24: null,
      congestion: null,
      meshNodes: null,
      routerAdminAccess: null,
      staticIpPossible: null,
      customerWillAddIotSsid: null,
      routerOnInverterRail: null,
      routerHasOwnUps: null,
    },
    signal: [],
    boards: [],
    rooms: [],
    hub: {
      location: null,
      socketWithin1m5: null,
      socketOnInverterRail: null,
      ethernetPossible: null,
      ethernetRunM: null,
      rssiDbm: null,
      ventilated: null,
      ambientConcern: null,
      physicallySecure: null,
      furthestNodeM: null,
      furthestNodeWalls: null,
    },
    gate: null,
    cameras: [],
    nvr: null,
    businessExtras: null,
    civil: [],
    photos: [],
    findings: [],
    expectations: EXPECTATIONS.map((expectation) => ({
      id: expectation.id,
      text: expectation.text,
      said: false,
      applicable: true,
    })),
    signOff: null,
    unknowns: [],
    updatedAt: at,
  };
}

/**
 * Apply a patch to one section.
 *
 * Typed per section rather than by dotted path, so a renamed field is a compile
 * error rather than a silently ignored write — the same reason the API readers
 * translate the wire shape in one place.
 */
export function patchSection<K extends SectionKey>(
  survey: Survey,
  section: K,
  change: Partial<Survey[K]>,
  at: number,
): Survey {
  return {
    ...survey,
    [section]: { ...(survey[section] as object), ...(change as object) },
    revision: survey.revision + 1,
    updatedAt: at,
  } as Survey;
}

export type SectionKey =
  | 'header'
  | 'supply'
  | 'db'
  | 'earthing'
  | 'inverter'
  | 'water'
  | 'network'
  | 'hub';

/** Replace a list-valued section (boards, rooms, photos, …). */
export function setList<K extends ListKey>(
  survey: Survey,
  key: K,
  value: Survey[K],
  at: number,
): Survey {
  return { ...survey, [key]: value, revision: survey.revision + 1, updatedAt: at } as Survey;
}

export type ListKey =
  | 'signal'
  | 'boards'
  | 'rooms'
  | 'cameras'
  | 'civil'
  | 'photos'
  | 'findings'
  | 'expectations';

/**
 * Record that a field could not be answered, and why.
 *
 * The paper sheet's instruction, enforced: never a blank, always `UNKNOWN` plus
 * a reason. Recording the same field twice replaces the reason rather than
 * accumulating notes nobody reads.
 */
export function markUnknown(
  survey: Survey,
  field: string,
  why: string,
  at: number,
): Survey {
  const reason = why.trim();
  if (reason.length === 0) {
    throw new Error(
      `marking ${field} UNKNOWN needs a reason. "UNKNOWN" on its own is a blank ` +
        'with more letters, and the office cannot price it.',
    );
  }
  const note: UnknownNote = { field, why: reason, at };
  return {
    ...survey,
    unknowns: [...survey.unknowns.filter((entry) => entry.field !== field), note],
    revision: survey.revision + 1,
    updatedAt: at,
  };
}

export function isMarkedUnknown(survey: Survey, field: string): boolean {
  return survey.unknowns.some((note) => note.field === field);
}

/** Add or replace a finding. Automatic findings never overwrite a human one. */
export function upsertFinding(survey: Survey, finding: Finding, at: number): Survey {
  const existing = survey.findings.find((entry) => entry.id === finding.id);
  if (existing !== undefined && !existing.automatic && finding.automatic) {
    return survey;
  }
  return {
    ...survey,
    findings: [
      ...survey.findings.filter((entry) => entry.id !== finding.id),
      existing !== undefined && !finding.automatic
        ? { ...existing, ...finding }
        : finding,
    ].sort((a, b) => a.id.localeCompare(b.id)),
    revision: survey.revision + 1,
    updatedAt: at,
  };
}

/** Tick one of the §18 expectations, or mark it not applicable to this site. */
export function setExpectation(
  survey: Survey,
  id: string,
  change: Partial<Pick<ExpectationTick, 'said' | 'applicable'>>,
  at: number,
): Survey {
  return {
    ...survey,
    expectations: survey.expectations.map((entry) =>
      entry.id === id ? { ...entry, ...change } : entry,
    ),
    revision: survey.revision + 1,
    updatedAt: at,
  };
}

// ------------------------------------------------------------- completeness

export interface SectionProgress {
  readonly section: string;
  readonly answered: number;
  readonly total: number;
  /** Fields still `null` and not marked UNKNOWN. The list the screen shows. */
  readonly missing: readonly string[];
}

/**
 * How much of the sheet is filled in.
 *
 * A field counts as answered when it is not `null` *or* when it has been marked
 * UNKNOWN with a reason. That is the paper sheet's own rule and it is the only
 * one that lets a survey be finished at a house where the inverter cupboard is
 * padlocked.
 */
export function progress(survey: Survey): readonly SectionProgress[] {
  const sections: readonly [string, Record<string, unknown>][] = [
    ['header', survey.header as unknown as Record<string, unknown>],
    ['supply', survey.supply as unknown as Record<string, unknown>],
    ['db', survey.db as unknown as Record<string, unknown>],
    ['earthing', survey.earthing as unknown as Record<string, unknown>],
    ['inverter', survey.inverter as unknown as Record<string, unknown>],
    ['water', survey.water as unknown as Record<string, unknown>],
    ['network', survey.network as unknown as Record<string, unknown>],
    ['hub', survey.hub as unknown as Record<string, unknown>],
  ];
  return sections.map(([name, body]) => {
    const keys = Object.keys(body).filter((key) => !Array.isArray(body[key]));
    const missing = keys.filter(
      (key) => body[key] === null && !isMarkedUnknown(survey, `${name}.${key}`),
    );
    return {
      section: name,
      answered: keys.length - missing.length,
      total: keys.length,
      missing: missing.map((key) => `${name}.${key}`),
    };
  });
}

/** One number for the header bar: 0..1 over every scalar field on the sheet. */
export function completeness(survey: Survey): number {
  const rows = progress(survey);
  const total = rows.reduce((sum, row) => sum + row.total, 0);
  const answered = rows.reduce((sum, row) => sum + row.answered, 0);
  return total === 0 ? 0 : Math.round((answered / total) * 100) / 100;
}

/** Does this job include a product? Drives which sections are required. */
export function hasProduct(survey: Survey, product: Product): boolean {
  return survey.header.products.includes(product);
}

/**
 * A stable content hash of everything a signature covers.
 *
 * FNV-1a, and explicitly not a security primitive: it exists so the office can
 * detect that a signed survey was edited afterwards, not to stop somebody
 * determined from forging one.
 */
export function contentHash(survey: Survey): string {
  const { signOff: _ignored, updatedAt: _also, revision: _third, ...rest } = survey;
  return fnv1a64(stableStringify(rest));
}

export function stableStringify(value: unknown): string {
  if (value === null || typeof value !== 'object') {
    return JSON.stringify(value) ?? 'null';
  }
  if (Array.isArray(value)) {
    return `[${value.map(stableStringify).join(',')}]`;
  }
  const record = value as Record<string, unknown>;
  const keys = Object.keys(record).sort();
  return `{${keys.map((key) => `${JSON.stringify(key)}:${stableStringify(record[key])}`).join(',')}}`;
}

export function fnv1a64(input: string): string {
  const prime = 0x100000001b3n;
  const mask = 0xffffffffffffffffn;
  let hash = 0xcbf29ce484222325n;
  for (const character of input) {
    const code = character.codePointAt(0) ?? 0;
    // Hash the code point's bytes, so the digest does not depend on the
    // platform's string representation.
    for (const byte of [code & 0xff, (code >> 8) & 0xff, (code >> 16) & 0xff]) {
      hash = (hash ^ BigInt(byte)) & mask;
      hash = (hash * prime) & mask;
    }
  }
  return hash.toString(16).padStart(16, '0');
}
