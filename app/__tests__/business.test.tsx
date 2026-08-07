/**
 * Veyviz Business — the parts a wrong answer costs money.
 *
 * Everything under test is plain TypeScript: the correlator, the review
 * workflow, the feed, attendance, footfall, camera health, the CSV and PDF
 * writers and the store. None of it imports `react-native`, which is why this
 * file runs on a CI box with no emulator — the same property `src/connection`
 * has and for the same reason.
 *
 * The tests are written against the *claims the code makes about itself*: that
 * a scan is consumed once, that an unpriced incident is never a zero, that a
 * confirmed rupee figure does not move afterwards, that a missing punch
 * produces no hours rather than none worked, and that a PDF this app writes is
 * a file a reader will actually open.
 */

import {
  DEFAULT_MATCH_WINDOW_MS,
  correlate,
  fnv1a64,
  incidentId,
  pairPasses,
  priceUnscanned,
} from '../src/business/correlate';
import {
  MIN_DISMISSAL_NOTE,
  ReviewRejected,
  applyReview,
  availableActions,
  isOpen,
  ownerOf,
  timeToDecisionMs,
} from '../src/business/review';
import { buildFeed, cashierRanking, matches, siteExposure } from '../src/business/feed';
import { computeAttendance, summariseAttendance } from '../src/business/attendance';
import {
  HOUR_MS,
  bucketFootfall,
  conversion,
  overallConversion,
} from '../src/business/footfall';
import { judgeCamera, rollupCameras, sitesNotFullyCovered } from '../src/business/cameras';
import { csvCell, parseCsv, toCsv, UTF8_BOM } from '../src/business/csv';
import { PdfDocument, fitText, textWidth, toWinAnsiCounted, wrapText } from '../src/business/pdf';
import {
  attendanceCsv,
  camerasCsv,
  formatTimestamp,
  incidentsCsv,
  incidentsPdf,
  type ReportContext,
} from '../src/business/reports';
import { DEFAULT_RETRY_DELAYS_MS, BusinessStore } from '../src/business/store';
import { VirtualClock, flushMicrotasks } from '../src/connection/clock';
import { asEpochMs, readIncident, readTransaction } from '../src/business/api';
import type { BusinessApi, ReviewPost, Window } from '../src/business/api';
import type {
  AttendancePunch,
  BusinessSite,
  CameraReport,
  FootfallCrossing,
  Incident,
  ItemPassEvent,
  PosLineItem,
  PosTransaction,
  Shift,
} from '../src/business/types';

// --------------------------------------------------------------- builders

const T0 = Date.UTC(2026, 3, 14, 6, 0, 0); // 11:30 IST, a busy Tuesday.

const SITE: BusinessSite = {
  id: 'kaloor',
  name: 'Kaloor',
  city: 'Kochi',
  timezone: 'Asia/Kolkata',
  tills: ['t1'],
  cameras: ['cam1'],
  medianItemRupees: 60,
};

function pass(overrides: Partial<ItemPassEvent> & { id: string; at: number }): ItemPassEvent {
  return {
    siteId: 'kaloor',
    tillId: 't1',
    cameraId: 'cam1',
    trackId: 1,
    confidence: 0.9,
    clipId: 'clip-1',
    ...overrides,
  };
}

function line(overrides: Partial<PosLineItem> & { at: number }): PosLineItem {
  return {
    sku: 'sku',
    description: 'item',
    quantity: 1,
    rupees: 100,
    voided: false,
    ...overrides,
  };
}

function basket(overrides: Partial<PosTransaction> & { id: string }): PosTransaction {
  const lines = overrides.lines ?? [];
  return {
    siteId: 'kaloor',
    tillId: 't1',
    cashierId: 'c9',
    cashierName: 'Anitha',
    openedAt: T0,
    closedAt: T0 + 60_000,
    totalRupees: lines.reduce((total, entry) => total + entry.rupees, 0),
    ...overrides,
    lines,
  };
}

function incident(overrides: Partial<Incident> & { id: string }): Incident {
  return {
    siteId: 'kaloor',
    siteName: 'Kaloor',
    kind: 'non_scan',
    at: T0,
    tillId: 't1',
    cameraId: 'cam1',
    clipId: null,
    itemsSeen: 3,
    itemsScanned: 2,
    unscannedCount: 1,
    rupees: 100,
    rupeeBasis: 'basket_mean',
    confidence: 0.8,
    posTransactionId: 'b1',
    cashierId: 'c9',
    cashierName: 'Anitha',
    status: 'new',
    confirmedRupees: null,
    review: [],
    ...overrides,
  };
}

const CONTEXT: ReportContext = {
  organisation: 'Kumar & Sons',
  from: T0,
  to: T0 + 86_400_000,
  generatedAt: T0 + 3600_000,
  utcOffsetMinutes: 330,
  generatedBy: 'manager@kumar',
};

// -------------------------------------------------------------- correlate

describe('non-scan correlation', () => {
  it('consumes each till scan once, so one beep cannot excuse three items', () => {
    // The sweethearting case: six items past the belt, four beeps.
    const passes = [0, 1000, 2000, 3000, 4000, 5000].map((offset, index) =>
      pass({ id: `p${index}`, at: T0 + offset }),
    );
    const lines = [0, 1000, 2000, 3000].map((offset) => line({ at: T0 + offset, rupees: 80 }));
    const result = correlate(passes, [basket({ id: 'b1', lines })], [SITE]);

    expect(result.incidents).toHaveLength(1);
    const [found] = result.incidents;
    expect(found?.itemsSeen).toBe(6);
    expect(found?.itemsScanned).toBe(4);
    expect(found?.unscannedCount).toBe(2);
  });

  it('produces no incident when the counts agree', () => {
    const passes = [0, 1200].map((offset, index) => pass({ id: `p${index}`, at: T0 + offset }));
    const lines = [200, 1000].map((offset) => line({ at: T0 + offset }));
    expect(correlate(passes, [basket({ id: 'b1', lines })], [SITE]).incidents).toHaveLength(0);
  });

  it('tolerates clock drift up to the match window and no further', () => {
    const inside = pairPasses(
      [pass({ id: 'p', at: T0 })],
      [line({ at: T0 + DEFAULT_MATCH_WINDOW_MS })],
      DEFAULT_MATCH_WINDOW_MS,
    );
    expect(inside.unmatchedPasses).toHaveLength(0);

    const outside = pairPasses(
      [pass({ id: 'p', at: T0 })],
      [line({ at: T0 + DEFAULT_MATCH_WINDOW_MS + 1 })],
      DEFAULT_MATCH_WINDOW_MS,
    );
    expect(outside.unmatchedPasses).toEqual([0]);
  });

  it('pairs the cheapest candidate first rather than the first one it meets', () => {
    const passes = [pass({ id: 'a', at: T0 }), pass({ id: 'b', at: T0 + 900 })];
    const lines = [line({ at: T0 + 950 }), line({ at: T0 + 100 })];
    const { pairs } = pairPasses(passes, lines, DEFAULT_MATCH_WINDOW_MS);
    // b(+900) is 50 ms from line 0; a(+0) is 100 ms from line 1. Both pair.
    expect(pairs).toHaveLength(2);
    expect(pairs[0]).toMatchObject({ passIndex: 1, lineIndex: 0, deltaMs: 50 });
  });

  it('ignores a voided line when counting what was rung', () => {
    const passes = [pass({ id: 'p0', at: T0 }), pass({ id: 'p1', at: T0 + 500 })];
    const lines = [line({ at: T0 }), line({ at: T0 + 500, voided: true })];
    const result = correlate(passes, [basket({ id: 'b1', lines })], [SITE]);
    expect(result.incidents[0]?.unscannedCount).toBe(1);
  });

  it('prices from the basket when it can', () => {
    expect(
      priceUnscanned(2, [line({ at: T0, rupees: 150, quantity: 1 }), line({ at: T0, rupees: 50 })], SITE),
    ).toEqual({ rupees: 200, basis: 'basket_mean' });
  });

  it("falls back to the shop's median when the basket has no priced lines", () => {
    expect(priceUnscanned(3, [], SITE)).toEqual({ rupees: 180, basis: 'site_median' });
  });

  it('refuses to invent a figure when nothing can price it', () => {
    const unpriced = priceUnscanned(2, [], { ...SITE, medianItemRupees: null });
    expect(unpriced.rupees).toBeNull();
    expect(unpriced.basis).toBe('unpriced');
    // The point of the whole exercise: not zero.
    expect(unpriced.rupees).not.toBe(0);
  });

  it('reports a till it cannot judge instead of calling it clean', () => {
    const result = correlate([pass({ id: 'p', at: T0 })], [], [SITE]);
    expect(result.incidents).toHaveLength(0);
    expect(result.skipped).toHaveLength(1);
    expect(result.skipped[0]?.reason).toMatch(/no POS export/);
    expect(result.skipped[0]?.passes).toBe(1);
  });

  it('reports passes that fell outside every basket', () => {
    const passes = [pass({ id: 'p', at: T0 + 10 * 60_000 })];
    const result = correlate(passes, [basket({ id: 'b1', lines: [line({ at: T0 })] })], [SITE]);
    expect(result.skipped[0]?.reason).toMatch(/outside any basket/);
  });

  it('drops low-confidence passes and counts them rather than accusing anyone', () => {
    const passes = [pass({ id: 'p', at: T0, confidence: 0.2 })];
    const result = correlate(passes, [basket({ id: 'b1', lines: [] })], [SITE]);
    expect(result.lowConfidenceDropped).toBe(1);
    expect(result.incidents).toHaveLength(0);
  });

  it('gives the same incident the same id on a re-run', () => {
    const passes = [pass({ id: 'p0', at: T0 }), pass({ id: 'p1', at: T0 + 500 })];
    const txns = [basket({ id: 'b1', lines: [line({ at: T0 })] })];
    const first = correlate(passes, txns, [SITE]).incidents[0];
    const second = correlate([...passes].reverse(), txns, [SITE]).incidents[0];
    expect(first?.id).toBe(second?.id);
    expect(incidentId('b1', ['x', 'y'])).toBe(incidentId('b1', ['y', 'x']));
  });

  it('hashes UTF-8 bytes, so a Malayalam till name is stable', () => {
    expect(fnv1a64('t1')).toHaveLength(16);
    expect(fnv1a64('കലൂർ')).not.toBe(fnv1a64('t1'));
    expect(fnv1a64('കലൂർ')).toBe(fnv1a64('കലൂർ'));
  });
});

// ----------------------------------------------------------------- review

describe('review workflow', () => {
  it('walks new → in_review → confirmed and refuses illegal jumps', () => {
    const start = incident({ id: 'i1' });
    const claimed = applyReview(start, { action: 'claim', actor: 'Renu', at: T0 + 1000 });
    expect(claimed.status).toBe('in_review');
    expect(ownerOf(claimed)).toBe('Renu');

    const confirmed = applyReview(claimed, { action: 'confirm', actor: 'Renu', at: T0 + 2000 });
    expect(confirmed.status).toBe('confirmed');
    expect(availableActions(confirmed)).toEqual(['reopen']);
    expect(() => applyReview(confirmed, { action: 'claim', actor: 'Renu', at: T0 })).toThrow(
      ReviewRejected,
    );
  });

  it('will not accept a dismissal without a reason', () => {
    const start = incident({ id: 'i1' });
    expect(() =>
      applyReview(start, { action: 'dismiss', actor: 'Renu', note: 'nope', at: T0 }),
    ).toThrow(/at least 8 characters/);
    const dismissed = applyReview(start, {
      action: 'dismiss',
      actor: 'Renu',
      note: 'returned bottle, not stock',
      at: T0,
    });
    expect(dismissed.status).toBe('dismissed');
    expect(dismissed.review[0]?.note).toBe('returned bottle, not stock');
  });

  it('will not accept an anonymous action', () => {
    expect(() => applyReview(incident({ id: 'i1' }), { action: 'claim', actor: '  ', at: T0 })).toThrow(
      /name the person/,
    );
  });

  it('freezes the rupee figure at confirmation and clears it on reopen', () => {
    const confirmed = applyReview(incident({ id: 'i1', rupees: 420 }), {
      action: 'confirm',
      actor: 'Renu',
      at: T0,
    });
    expect(confirmed.confirmedRupees).toBe(420);

    // A later POS correction moves `rupees` but must not move the approved figure.
    const corrected = { ...confirmed, rupees: 999 };
    expect(corrected.confirmedRupees).toBe(420);

    const reopened = applyReview(corrected, {
      action: 'reopen',
      actor: 'Head office',
      note: 'stock count disagreed',
      at: T0 + 10,
    });
    expect(reopened.confirmedRupees).toBeNull();
    expect(reopened.status).toBe('in_review');
  });

  it('reports how long a decision took, and nothing when it is still open', () => {
    const open = incident({ id: 'i1' });
    expect(timeToDecisionMs(open)).toBeNull();
    expect(isOpen(open)).toBe(true);
    const decided = applyReview(open, { action: 'confirm', actor: 'R', at: T0 + 90_000 });
    expect(timeToDecisionMs(decided)).toBe(90_000);
    expect(isOpen(decided)).toBe(false);
  });
});

// ------------------------------------------------------------------- feed

describe('the multi-site feed', () => {
  const rows: Incident[] = [
    incident({ id: 'a', rupees: 40, at: T0 + 5000 }),
    incident({ id: 'b', rupees: 6000, at: T0 }),
    incident({ id: 'c', rupees: null, rupeeBasis: 'unpriced', at: T0 + 9000 }),
    incident({ id: 'd', siteId: 'palarivattom', siteName: 'Palarivattom', rupees: 500 }),
  ];

  it('sorts by money by default and puts unpriced rows last but present', () => {
    const feed = buildFeed(rows);
    const kaloor = feed.groups.find((group) => group.siteId === 'kaloor');
    expect(kaloor?.incidents.map((row) => row.id)).toEqual(['b', 'a', 'c']);
    expect(feed.unpricedCount).toBe(1);
  });

  it('ranks the worst branch first', () => {
    expect(buildFeed(rows).groups.map((group) => group.siteId)).toEqual([
      'kaloor',
      'palarivattom',
    ]);
  });

  it('never drops an unpriced row on a money threshold', () => {
    const feed = buildFeed(rows, { minRupees: 100 });
    const ids = feed.groups.flatMap((group) => group.incidents.map((row) => row.id));
    expect(ids).toContain('c'); // unpriced survives
    expect(ids).not.toContain('a'); // ₹40 does not
  });

  it('totals only the rows that have a number', () => {
    const feed = buildFeed(rows);
    expect(feed.exposureRupees).toBe(6540);
  });

  it('filters by site, status, window and free text', () => {
    expect(matches(rows[0]!, { siteIds: ['palarivattom'] })).toBe(false);
    expect(matches(rows[0]!, { statuses: ['confirmed'] })).toBe(false);
    expect(matches(rows[0]!, { from: T0 + 6000 })).toBe(false);
    expect(matches(rows[0]!, { query: 'anitha' })).toBe(true);
    expect(matches(rows[0]!, { query: 'suresh' })).toBe(false);
  });

  it('computes each branch share of the chain total', () => {
    const exposure = siteExposure(buildFeed(rows));
    expect(exposure[0]?.siteId).toBe('kaloor');
    expect(exposure[0]?.share).toBeCloseTo(6040 / 6540, 3);
  });

  it('ranks cashiers on confirmed incidents only', () => {
    const confirmed = applyReview(incident({ id: 'x', rupees: 700 }), {
      action: 'confirm',
      actor: 'Renu',
      at: T0,
    });
    const ranking = cashierRanking([confirmed, incident({ id: 'y', rupees: 5000 })]);
    expect(ranking).toHaveLength(1);
    expect(ranking[0]).toMatchObject({ cashierId: 'c9', confirmed: 1, rupees: 700 });
  });
});

// ------------------------------------------------------------- attendance

describe('attendance', () => {
  const IST = 330;
  const day = Date.UTC(2026, 3, 14, 0, 0, 0);
  const at = (hour: number, minute = 0): number =>
    day + (hour * 60 + minute - IST) * 60_000;

  function punch(overrides: Partial<AttendancePunch> & { at: number; direction: 'in' | 'out' }): AttendancePunch {
    return { staffId: 's1', staffName: 'Suresh', siteId: 'kaloor', source: 'badge', ...overrides };
  }

  it('computes hours from the first in and the last out', () => {
    const days = computeAttendance(
      [punch({ at: at(9), direction: 'in' }), punch({ at: at(17, 30), direction: 'out' })],
      [],
      { utcOffsetMinutes: IST },
    );
    expect(days).toHaveLength(1);
    expect(days[0]?.hours).toBeCloseTo(8.5, 2);
    expect(days[0]?.status).toBe('present');
  });

  it('shows no hours at all when a punch is missing', () => {
    const days = computeAttendance([punch({ at: at(9), direction: 'in' })], [], {
      utcOffsetMinutes: IST,
    });
    expect(days[0]?.hours).toBeNull();
    expect(days[0]?.hours).not.toBe(0);
    expect(days[0]?.status).toBe('incomplete');
    expect(days[0]?.note).toMatch(/not shown rather than guessed/);
  });

  it('refuses a span longer than a shift can be', () => {
    const days = computeAttendance(
      [punch({ at: at(6), direction: 'in' }), punch({ at: at(23, 30), direction: 'out' })],
      [],
      { utcOffsetMinutes: IST },
    );
    expect(days[0]?.status).toBe('incomplete');
    expect(days[0]?.hours).toBeNull();
  });

  it('debounces a badge double-tap', () => {
    const days = computeAttendance(
      [
        punch({ at: at(9), direction: 'in' }),
        punch({ at: at(9, 0) + 3000, direction: 'in' }),
        punch({ at: at(17), direction: 'out' }),
      ],
      [],
      { utcOffsetMinutes: IST },
    );
    expect(days[0]?.firstIn).toBe(at(9));
    expect(days[0]?.hours).toBeCloseTo(8, 2);
  });

  it('is late only past the rostered grace', () => {
    const shift: Shift = {
      staffId: 's1',
      siteId: 'kaloor',
      date: '2026-04-14',
      startMinute: 9 * 60,
      endMinute: 18 * 60,
      graceMinutes: 10,
    };
    const onTime = computeAttendance(
      [punch({ at: at(9, 8), direction: 'in' }), punch({ at: at(18), direction: 'out' })],
      [shift],
      { utcOffsetMinutes: IST },
    );
    expect(onTime[0]?.status).toBe('present');
    expect(onTime[0]?.lateMinutes).toBe(8);

    const late = computeAttendance(
      [punch({ at: at(9, 40), direction: 'in' }), punch({ at: at(18), direction: 'out' })],
      [shift],
      { utcOffsetMinutes: IST },
    );
    expect(late[0]?.status).toBe('late');
    expect(late[0]?.lateMinutes).toBe(40);
  });

  it('reports an absence only against a roster', () => {
    const shift: Shift = {
      staffId: 's2',
      siteId: 'kaloor',
      date: '2026-04-14',
      startMinute: 540,
      endMinute: 1080,
      graceMinutes: 10,
    };
    const days = computeAttendance([], [shift], { utcOffsetMinutes: IST });
    expect(days).toHaveLength(1);
    expect(days[0]?.status).toBe('absent');
    // With no roster there is nothing to be absent from, so no row at all.
    expect(computeAttendance([], [], { utcOffsetMinutes: IST })).toHaveLength(0);
  });

  it('excludes uncomputable days from the hours total and says how many', () => {
    const days = computeAttendance(
      [
        punch({ at: at(9), direction: 'in' }),
        punch({ at: at(17), direction: 'out' }),
        punch({ at: at(9) + 86_400_000, direction: 'in' }),
      ],
      [],
      { utcOffsetMinutes: IST },
    );
    const [summary] = summariseAttendance(days);
    expect(summary?.hours).toBeCloseTo(8, 2);
    expect(summary?.hoursMissingDays).toBe(1);
  });
});

// --------------------------------------------------------------- footfall

describe('footfall and conversion', () => {
  const crossings: FootfallCrossing[] = [
    { siteId: 'kaloor', at: T0 + 60_000, direction: 'in' },
    { siteId: 'kaloor', at: T0 + 120_000, direction: 'in' },
    { siteId: 'kaloor', at: T0 + HOUR_MS + 60_000, direction: 'out' },
    { siteId: 'other', at: T0 + 60_000, direction: 'in' },
  ];

  it('buckets by the hour and ignores other sites and out-of-window rows', () => {
    const series = bucketFootfall('kaloor', crossings, {
      bucketMs: HOUR_MS,
      from: T0,
      to: T0 + 2 * HOUR_MS,
    });
    expect(series.buckets).toHaveLength(2);
    expect(series.buckets[0]?.entered).toBe(2);
    expect(series.buckets[1]?.exited).toBe(1);
    expect(series.entered).toBe(2);
    expect(series.peak?.startedAt).toBe(T0);
  });

  it('floors occupancy at zero and counts how often it had to', () => {
    const series = bucketFootfall(
      'kaloor',
      [{ siteId: 'kaloor', at: T0 + 1000, direction: 'out' }],
      { bucketMs: HOUR_MS, from: T0, to: T0 + HOUR_MS },
    );
    expect(series.buckets[0]?.occupancy).toBe(0);
    expect(series.occupancyClamped).toBe(1);
  });

  it('does not divide by a door camera that counted nobody', () => {
    const series = bucketFootfall('kaloor', [], {
      bucketMs: HOUR_MS,
      from: T0,
      to: T0 + HOUR_MS,
    });
    const rows = conversion(series, [{ at: T0 + 100, rupees: 500 }]);
    expect(rows[0]?.rate).toBeNull();
    expect(rows[0]?.transactions).toBe(1);
    expect(overallConversion(series, []).rate).toBeNull();
  });

  it('computes conversion and rupees per visitor when it can', () => {
    const series = bucketFootfall('kaloor', crossings, {
      bucketMs: HOUR_MS,
      from: T0,
      to: T0 + HOUR_MS,
    });
    const rows = conversion(series, [{ at: T0 + 100, rupees: 500 }]);
    expect(rows[0]?.rate).toBeCloseTo(0.5, 4);
    expect(rows[0]?.rupeesPerVisitor).toBeCloseTo(250, 2);
  });
});

// ---------------------------------------------------------------- cameras

describe('camera health', () => {
  function report(overrides: Partial<CameraReport>): CameraReport {
    return {
      cameraId: 'cam1',
      siteId: 'kaloor',
      name: 'Till 1',
      lastFrameAt: T0,
      fps: 12,
      requiredFps: 10,
      rtspReachable: true,
      inferenceMs: 40,
      ...overrides,
    };
  }

  it('calls a healthy stream ok', () => {
    expect(judgeCamera(report({}), { now: T0 + 2000 }).verdict).toBe('ok');
  });

  it('calls a stream that is up but not keeping up blind', () => {
    const judged = judgeCamera(report({ fps: 3 }), { now: T0 + 1000 });
    expect(judged.verdict).toBe('blind');
    expect(judged.reason).toMatch(/picture looks fine/);
  });

  it('calls a slow detector blind too', () => {
    expect(judgeCamera(report({ inferenceMs: 400 }), { now: T0 }).verdict).toBe('blind');
  });

  it('never calls a camera that has produced no frame healthy', () => {
    const judged = judgeCamera(report({ lastFrameAt: null, fps: null }), { now: T0 });
    expect(judged.verdict).toBe('unknown');
    expect(judged.ageMs).toBeNull();
  });

  it('calls a refused RTSP stream offline whatever else it says', () => {
    expect(judgeCamera(report({ rtspReachable: false }), { now: T0 }).verdict).toBe('offline');
  });

  it('sorts worst first and flags the sites whose numbers cannot be trusted', () => {
    const rollup = rollupCameras(
      [
        report({ cameraId: 'good' }),
        report({ cameraId: 'blind', fps: 1 }),
        report({ cameraId: 'gone', siteId: 'palarivattom', rtspReachable: false }),
      ],
      { now: T0 + 1000 },
    );
    expect(rollup.cameras.map((camera) => camera.verdict)).toEqual(['offline', 'blind', 'ok']);
    expect(rollup.anyNotAnalysing).toBe(true);
    expect(sitesNotFullyCovered(rollup)).toEqual(['kaloor', 'palarivattom']);
  });
});

// -------------------------------------------------------------------- CSV

describe('CSV export', () => {
  it('quotes separators, quotes and newlines', () => {
    expect(csvCell('Kumar & Sons, Kaloor')).toBe('"Kumar & Sons, Kaloor"');
    expect(csvCell('he said "no"')).toBe('"he said ""no"""');
    expect(csvCell('two\nlines')).toBe('"two\nlines"');
  });

  it('neutralises a cell a spreadsheet would execute', () => {
    expect(csvCell('=1+1')).toBe("'=1+1");
    expect(csvCell('@SUM(A1)')).toBe("'@SUM(A1)");
    expect(csvCell('-cmd')).toBe("'-cmd");
    // A negative number is a number, not a formula.
    expect(csvCell(-500)).toBe('-500');
  });

  it('writes an unknown as an empty cell, never a zero', () => {
    expect(csvCell(null)).toBe('');
    expect(csvCell(undefined)).toBe('');
  });

  it('round-trips through its own parser, BOM and all', () => {
    const text = toCsv({
      headers: ['site', 'note'],
      rows: [['Kaloor', 'has, a comma'], ['Palarivattom', null]],
    });
    expect(text.startsWith(UTF8_BOM)).toBe(true);
    expect(parseCsv(text)).toEqual([
      ['site', 'note'],
      ['Kaloor', 'has, a comma'],
      ['Palarivattom', ''],
    ]);
  });

  it('refuses a ragged table rather than shifting a column', () => {
    expect(() => toCsv({ headers: ['a', 'b'], rows: [['only one']] })).toThrow(/ragged/);
  });
});

// -------------------------------------------------------------------- PDF

describe('PDF export', () => {
  it('measures Helvetica the way Helvetica measures', () => {
    // 'i' is narrow, 'M' is wide. A layout engine that thinks otherwise
    // produces tables whose columns overlap.
    expect(textWidth('i', 10)).toBeLessThan(textWidth('M', 10));
    expect(textWidth('iiii', 10)).toBeCloseTo(4 * 2.22, 2);
    expect(textWidth('abc', 10, 'bold')).toBeGreaterThan(textWidth('abc', 10));
  });

  it('truncates with an ellipsis rather than overflowing a column', () => {
    const fitted = fitText('Palarivattom Junction Branch', 60, 9);
    expect(fitted.endsWith('...')).toBe(true);
    expect(textWidth(fitted, 9)).toBeLessThanOrEqual(60);
  });

  it('wraps to a width and hard-splits a word that cannot fit', () => {
    const lines = wrapText('one two three four five six seven', 60, 9);
    expect(lines.length).toBeGreaterThan(1);
    for (const wrapped of lines) {
      expect(textWidth(wrapped, 9)).toBeLessThanOrEqual(60.001);
    }
    expect(wrapText('AAAAAAAAAAAAAAAAAAAAAAAA', 20, 9).length).toBeGreaterThan(1);
  });

  it('reports the characters the core fonts cannot draw instead of hiding them', () => {
    const rupee = toWinAnsiCounted('₹1,240');
    expect(rupee.text).toBe('Rs.1,240');
    expect(rupee.dropped).toBe(0);

    const malayalam = toWinAnsiCounted('കലൂർ');
    expect(malayalam.dropped).toBeGreaterThan(0);
    expect(malayalam.text).toMatch(/^\?+$/);
  });

  it('writes a structurally valid file: header, objects, xref and trailer', () => {
    const doc = new PdfDocument({ title: 'Incident report', subtitle: 'April', footer: 'Veyviz' });
    doc.heading('By site');
    doc.table(
      [
        { header: 'Site', weight: 2 },
        { header: 'Rs.', weight: 1, align: 'right' },
      ],
      Array.from({ length: 120 }, (_, index) => [`Branch ${index}`, `${index * 10}.00`]),
    );
    const out = doc.render();

    expect(out.startsWith('%PDF-1.4\n')).toBe(true);
    expect(out.trimEnd().endsWith('%%EOF')).toBe(true);
    // More than one page: 120 rows do not fit on one A4 sheet.
    expect(doc.pageCount).toBeGreaterThan(1);

    const startxref = /startxref\n(\d+)\n%%EOF/.exec(out);
    expect(startxref).not.toBeNull();
    const xrefOffset = Number(startxref?.[1]);
    expect(out.slice(xrefOffset, xrefOffset + 4)).toBe('xref');

    // Every offset in the table has to land exactly on its object header, or a
    // reader rejects the file. This is the assertion that makes the writer real.
    const table = out.slice(xrefOffset);
    const entries = [...table.matchAll(/^(\d{10}) 00000 n $/gm)].map((match) => Number(match[1]));
    expect(entries.length).toBeGreaterThan(6);
    entries.forEach((offset, index) => {
      expect(out.slice(offset, offset + `${index + 1} 0 obj`.length)).toBe(`${index + 1} 0 obj`);
    });

    // Declared stream lengths must match the bytes actually written.
    for (const match of out.matchAll(/<< \/Length (\d+) >>\nstream\n/g)) {
      const declared = Number(match[1]);
      const start = (match.index ?? 0) + match[0].length;
      expect(out.slice(start + declared, start + declared + 10)).toBe('\nendstream');
    }

    // One page object and one content stream per page, plus catalog/pages/fonts.
    const objectCount = [...out.matchAll(/^\d+ 0 obj$/gm)].length;
    expect(objectCount).toBe(5 + doc.pageCount * 2);
  });

  it('emits bytes, one per character, for the share sheet', () => {
    const bytes = new PdfDocument({ title: 'x' }).toBytes();
    expect(bytes).toBeInstanceOf(Uint8Array);
    expect(bytes[0]).toBe('%'.charCodeAt(0));
    expect(bytes.every((byte) => byte <= 0xff)).toBe(true);
  });
});

// ---------------------------------------------------------------- reports

describe('reports', () => {
  it('formats a timestamp in the site offset, not the phone one', () => {
    expect(formatTimestamp(T0, 330)).toBe('2026-04-14 11:30');
    expect(formatTimestamp(null, 330)).toBe('');
  });

  it('leaves the rupee cell empty for an unpriced incident', () => {
    const csv = incidentsCsv([incident({ id: 'i', rupees: null, rupeeBasis: 'unpriced' })], CONTEXT);
    const rows = parseCsv(csv);
    const header = rows[0] ?? [];
    const row = rows[1] ?? [];
    expect(row[header.indexOf('rupees_at_risk')]).toBe('');
    expect(row[header.indexOf('rupee_basis')]).toBe('unpriced');
  });

  it('carries the decision, its author and how long it took', () => {
    const decided = applyReview(incident({ id: 'i' }), {
      action: 'dismiss',
      actor: 'Renu',
      note: 'returned bottle',
      at: T0 + 300_000,
    });
    const rows = parseCsv(incidentsCsv([decided], CONTEXT));
    const header = rows[0] ?? [];
    const row = rows[1] ?? [];
    expect(row[header.indexOf('decided_by')]).toBe('Renu');
    expect(row[header.indexOf('decided_after_minutes')]).toBe('5');
    expect(row[header.indexOf('note')]).toBe('returned bottle');
  });

  it('says on the page that unpriced rows are excluded from the totals', () => {
    const feed = buildFeed([
      incident({ id: 'a', rupees: 100 }),
      incident({ id: 'b', rupees: null, rupeeBasis: 'unpriced' }),
    ]);
    const text = incidentsPdf(feed, CONTEXT).render();
    expect(text).toMatch(/not included in either total/);
    expect(text).toMatch(/not zero-value incidents/);
  });

  it('warns in the PDF when characters had to be dropped', () => {
    const feed = buildFeed([incident({ id: 'a', siteName: 'കലൂർ', rupees: 100 })]);
    const doc = incidentsPdf(feed, CONTEXT);
    doc.render();
    expect(doc.droppedCharacters).toBeGreaterThan(0);
    expect(doc.render()).toMatch(/Export the CSV instead/);
  });

  it('writes an attendance CSV whose hours cell is blank, not zero', () => {
    const csv = attendanceCsv(
      [
        {
          staffId: 's1',
          staffName: 'Suresh',
          siteId: 'kaloor',
          date: '2026-04-14',
          firstIn: T0,
          lastOut: null,
          hours: null,
          lateMinutes: null,
          status: 'incomplete',
          note: 'no punch out',
        },
      ],
      CONTEXT,
    );
    const rows = parseCsv(csv);
    expect(rows[1]?.[(rows[0] ?? []).indexOf('hours')]).toBe('');
  });

  it('writes a camera CSV a shop owner can forward to their CCTV installer', () => {
    const cameras = rollupCameras(
      [
        {
          cameraId: 'cam1',
          siteId: 'kaloor',
          name: 'Till 1',
          lastFrameAt: null,
          fps: null,
          requiredFps: 10,
          rtspReachable: true,
          inferenceMs: null,
        },
      ],
      { now: T0 },
    ).cameras;
    const rows = parseCsv(camerasCsv(cameras, CONTEXT));
    const header = rows[0] ?? [];
    expect(rows[1]?.[header.indexOf('verdict')]).toBe('unknown');
    expect(rows[1]?.[header.indexOf('reason')]).toMatch(/never delivered a frame/);
  });
});

// ------------------------------------------------------------------ store

class FakeApi implements BusinessApi {
  incidentsToReturn: Incident[] = [];
  postFailures = 0;
  readonly posted: ReviewPost[] = [];

  async sites(): Promise<BusinessSite[]> {
    return [SITE];
  }

  async incidents(_window: Window): Promise<Incident[]> {
    return this.incidentsToReturn;
  }

  async itemPasses(): Promise<ItemPassEvent[]> {
    return [];
  }

  async posTransactions(): Promise<PosTransaction[]> {
    return [];
  }

  async punches(): Promise<AttendancePunch[]> {
    return [];
  }

  async shifts(): Promise<Shift[]> {
    return [];
  }

  async footfall(): Promise<FootfallCrossing[]> {
    return [];
  }

  async cameras(): Promise<CameraReport[]> {
    return [];
  }

  async postReview(review: ReviewPost): Promise<Incident> {
    if (this.postFailures > 0) {
      this.postFailures -= 1;
      throw new Error('the shop WiFi dropped');
    }
    this.posted.push(review);
    const found = this.incidentsToReturn.find((row) => row.id === review.incidentId);
    return applyReview(found ?? incident({ id: review.incidentId }), {
      action: review.action,
      actor: review.actor,
      note: review.note,
      at: review.at,
    });
  }
}

describe('the Business store on a shop network', () => {
  const window: Window = { from: T0, to: T0 + 86_400_000 };

  it('keeps the last good data on screen when a refresh fails', async () => {
    const api = new FakeApi();
    api.incidentsToReturn = [incident({ id: 'i1' })];
    const store = new BusinessStore({ api, clock: new VirtualClock(T0) });
    await store.refresh(window);
    expect(store.snapshot().incidents).toHaveLength(1);
    expect(store.snapshot().loadedAt).toBe(T0);

    api.incidents = async () => {
      throw new Error('unreachable');
    };
    await store.refresh(window);
    // The list is still there, and the screen can say it is stale.
    expect(store.snapshot().incidents).toHaveLength(1);
    expect(store.snapshot().loadedAt).toBe(T0);
    expect(store.snapshot().error).toBe('unreachable');
  });

  it('applies a review immediately and keeps it queued until it lands', async () => {
    const api = new FakeApi();
    api.incidentsToReturn = [incident({ id: 'i1' })];
    const store = new BusinessStore({ api, clock: new VirtualClock(T0) });
    await store.refresh(window);

    api.postFailures = 1;
    await store.review('i1', { action: 'confirm', actor: 'Renu', at: T0 + 5 });

    // The manager's tap took effect on the phone even though the post failed.
    expect(store.snapshot().incidents[0]?.status).toBe('confirmed');
    expect(store.snapshot().pendingReviews).toBe(1);
    expect(api.posted).toHaveLength(0);

    await store.flush();
    expect(api.posted).toHaveLength(1);
    expect(store.snapshot().pendingReviews).toBe(0);
  });

  it('does not let a refresh roll a queued decision back under the finger', async () => {
    const api = new FakeApi();
    api.incidentsToReturn = [incident({ id: 'i1' })];
    const store = new BusinessStore({ api, clock: new VirtualClock(T0) });
    await store.refresh(window);

    api.postFailures = 5;
    await store.review('i1', { action: 'confirm', actor: 'Renu', at: T0 + 5 });
    await store.refresh(window); // server still reports it as `new`
    expect(store.snapshot().incidents[0]?.status).toBe('confirmed');
  });

  it('refuses an illegal transition locally rather than discovering it at the server', async () => {
    const api = new FakeApi();
    api.incidentsToReturn = [incident({ id: 'i1' })];
    const store = new BusinessStore({ api, clock: new VirtualClock(T0) });
    await store.refresh(window);
    await expect(
      store.review('i1', { action: 'dismiss', actor: 'Renu', note: 'no', at: T0 }),
    ).rejects.toThrow(new RegExp(`${MIN_DISMISSAL_NOTE} characters`));
  });

  /**
   * `retryDelaysMs` and `DEFAULT_RETRY_DELAYS_MS` were declared, exported and
   * documented as "retried until it lands" — and nothing rescheduled anything.
   * A failed post sat in the outbox until the manager happened to pull to
   * refresh, and the case where that never happens is the manager who confirms
   * a loss and puts the phone back in their pocket.
   */
  it('retries a failed review on its own, on the backoff it advertises', async () => {
    const api = new FakeApi();
    api.incidentsToReturn = [incident({ id: 'i1' })];
    const clock = new VirtualClock(T0);
    const store = new BusinessStore({ api, clock, retryDelaysMs: [1000, 5000] });
    await store.refresh(window);

    api.postFailures = 2;
    await store.review('i1', { action: 'confirm', actor: 'Renu', at: T0 + 5 });
    expect(api.posted).toHaveLength(0);
    expect(store.retryArmed).toBe(true);

    // Nothing before the first delay is up.
    clock.advance(999);
    await flushMicrotasks();
    expect(api.posted).toHaveLength(0);

    // First retry: still refused, so a second is armed at the next delay.
    clock.advance(1);
    await flushMicrotasks();
    expect(store.snapshot().pendingReviews).toBe(1);
    expect(store.retryArmed).toBe(true);

    clock.advance(5000);
    await flushMicrotasks();
    expect(api.posted).toHaveLength(1);
    expect(store.snapshot().pendingReviews).toBe(0);
    expect(store.retryArmed).toBe(false);
    store.stop();
  });

  it('keeps trying on the longest delay rather than giving up', async () => {
    const api = new FakeApi();
    api.incidentsToReturn = [incident({ id: 'i1' })];
    const clock = new VirtualClock(T0);
    const store = new BusinessStore({ api, clock, retryDelaysMs: [10, 20] });
    await store.refresh(window);

    api.postFailures = 6;
    await store.review('i1', { action: 'confirm', actor: 'Renu', at: T0 + 5 });
    for (let attempt = 0; attempt < 6; attempt += 1) {
      clock.advance(20);
      await flushMicrotasks();
    }
    // Six refusals, more than the two delays listed, and it still landed.
    expect(api.posted).toHaveLength(1);
    expect(store.snapshot().pendingReviews).toBe(0);
    store.stop();
  });

  it('stopping the store keeps the queued review rather than dropping it', async () => {
    const api = new FakeApi();
    api.incidentsToReturn = [incident({ id: 'i1' })];
    const clock = new VirtualClock(T0);
    const store = new BusinessStore({ api, clock });
    await store.refresh(window);

    api.postFailures = 3;
    await store.review('i1', { action: 'confirm', actor: 'Renu', at: T0 + 5 });
    store.stop();
    expect(store.retryArmed).toBe(false);
    expect(clock.pendingTimers).toBe(0);
    // The manager's decision is still owed to the server, not discarded.
    expect(store.pendingReviews).toHaveLength(1);
  });

  it('refuses an empty backoff rather than silently never retrying', () => {
    expect(() => new BusinessStore({ api: new FakeApi(), retryDelaysMs: [] })).toThrow(
      /at least one retry delay/,
    );
    expect(DEFAULT_RETRY_DELAYS_MS.length).toBeGreaterThan(0);
  });
});

// ---------------------------------------------------------------- readers

describe('wire readers', () => {
  it('reads unix seconds and ISO strings alike', () => {
    expect(asEpochMs(1_776_000_000)).toBe(1_776_000_000_000);
    expect(asEpochMs(1_776_000_000_000)).toBe(1_776_000_000_000);
    expect(asEpochMs('2026-04-14T06:00:00Z')).toBe(T0);
    expect(asEpochMs(undefined)).toBe(0);
  });

  it('never turns a missing rupee value into a zero', () => {
    const read = readIncident({ id: 'i', site_id: 'kaloor', items_seen: 3, items_scanned: 1 });
    expect(read.rupees).toBeNull();
    expect(read.rupeeBasis).toBe('unpriced');
    expect(read.unscannedCount).toBe(2);
    expect(read.status).toBe('new');
  });

  it('totals a basket when the wire did not', () => {
    const txn = readTransaction({
      id: 'b1',
      site_id: 'kaloor',
      till_id: 't1',
      lines: [{ rupees: 40, at: '2026-04-14T06:00:00Z' }, { rupees: 60, at: 1_776_000_000 }],
    });
    expect(txn.totalRupees).toBe(100);
    expect(txn.lines[1]?.at).toBe(1_776_000_000_000);
  });
});
