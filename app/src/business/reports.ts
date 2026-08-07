/**
 * The documents the Business shell hands over.
 *
 * Everything here is a pure function from domain objects to a string (CSV) or
 * bytes (PDF). Nothing writes a file and nothing opens a share sheet — those
 * are platform calls, injected at the screen. That keeps the interesting part,
 * which is *what the document says*, testable with `npx jest`.
 *
 * ONE RULE RUNS THROUGH ALL OF THEM
 * ---------------------------------
 * A total is only ever the sum of rows that had a number, and every document
 * that shows a total also shows how many rows were left out of it. A weekly
 * loss report reading "₹42,300" over a feed where nine incidents could not be
 * priced is a report that will be contradicted by the stock count, and the
 * person it embarrasses is the one who forwarded it.
 */

import { toCsv, type CsvTable } from './csv';
import { PdfDocument } from './pdf';
import { siteExposure, type Feed } from './feed';
import { timeToDecisionMs } from './review';
import type { AttendanceDay, CameraHealth, Incident } from './types';
import type { ConversionRow, FootfallSeries } from './footfall';

export interface ReportContext {
  /** Chain or company name, printed at the top. */
  readonly organisation: string;
  /** Epoch ms window the report covers. */
  readonly from: number;
  readonly to: number;
  /** Epoch ms the report was produced. Injected, never a host clock read. */
  readonly generatedAt: number;
  /** Minutes east of UTC, for every timestamp printed. */
  readonly utcOffsetMinutes: number;
  /** Who pressed export. It goes on the page; a loss report is evidence. */
  readonly generatedBy: string;
}

// ------------------------------------------------------------------- format

export function formatTimestamp(epochMs: number | null, offsetMinutes: number): string {
  if (epochMs === null || !Number.isFinite(epochMs)) {
    return '';
  }
  const shifted = new Date(epochMs + offsetMinutes * 60_000);
  const pad = (value: number): string => String(value).padStart(2, '0');
  return (
    `${shifted.getUTCFullYear()}-${pad(shifted.getUTCMonth() + 1)}-${pad(shifted.getUTCDate())} ` +
    `${pad(shifted.getUTCHours())}:${pad(shifted.getUTCMinutes())}`
  );
}

/** Rupees for a document cell. `null` becomes an empty cell, never `0`. */
export function rupeeCell(value: number | null): string {
  return value === null || !Number.isFinite(value) ? '' : value.toFixed(2);
}

function windowLine(context: ReportContext): string {
  return (
    `${formatTimestamp(context.from, context.utcOffsetMinutes)} to ` +
    `${formatTimestamp(context.to, context.utcOffsetMinutes)} ` +
    `(UTC${context.utcOffsetMinutes >= 0 ? '+' : '-'}` +
    `${String(Math.floor(Math.abs(context.utcOffsetMinutes) / 60)).padStart(2, '0')}:` +
    `${String(Math.abs(context.utcOffsetMinutes) % 60).padStart(2, '0')})`
  );
}

// ---------------------------------------------------------------- incidents

export const INCIDENT_COLUMNS: readonly string[] = [
  'incident_id',
  'site',
  'till',
  'at_local',
  'kind',
  'items_seen',
  'items_scanned',
  'unscanned',
  'rupees_at_risk',
  'rupee_basis',
  'confirmed_rupees',
  'confidence',
  'cashier',
  'pos_transaction',
  'status',
  'decided_by',
  'decided_after_minutes',
  'note',
];

export function incidentsCsvTable(
  incidents: readonly Incident[],
  context: ReportContext,
): CsvTable {
  return {
    headers: [...INCIDENT_COLUMNS],
    rows: incidents.map((incident) => {
      const decision = [...incident.review]
        .reverse()
        .find((entry) => entry.toStatus === 'confirmed' || entry.toStatus === 'dismissed');
      const decidedAfter = timeToDecisionMs(incident);
      return [
        incident.id,
        incident.siteName,
        incident.tillId,
        formatTimestamp(incident.at, context.utcOffsetMinutes),
        incident.kind,
        incident.itemsSeen,
        incident.itemsScanned,
        incident.unscannedCount,
        incident.rupees,
        incident.rupeeBasis,
        incident.confirmedRupees,
        incident.confidence,
        incident.cashierName ?? incident.cashierId,
        incident.posTransactionId,
        incident.status,
        decision?.actor ?? null,
        decidedAfter === null ? null : Math.round(decidedAfter / 60_000),
        decision?.note ?? null,
      ];
    }),
  };
}

export function incidentsCsv(incidents: readonly Incident[], context: ReportContext): string {
  return toCsv(incidentsCsvTable(incidents, context));
}

/**
 * The incident report a shop owner forwards.
 *
 * Front matter, a per-site exposure table, the incident table, and — the part
 * that stops the document being misread — an explicit line about the rows that
 * could not be priced.
 */
export function incidentsPdf(feed: Feed, context: ReportContext): PdfDocument {
  const doc = new PdfDocument({
    title: `${context.organisation} — incident report`,
    subtitle: windowLine(context),
    footer: `Veyviz Business · generated ${formatTimestamp(
      context.generatedAt,
      context.utcOffsetMinutes,
    )} by ${context.generatedBy}`,
  });

  const all = feed.groups.flatMap((group) => group.incidents);
  doc.keyValues([
    ['Sites', String(feed.groups.length)],
    ['Incidents', String(feed.total)],
    ['Still open', String(feed.openCount)],
    ['At risk', `Rs. ${feed.exposureRupees.toFixed(2)}`],
    ['Confirmed loss', `Rs. ${feed.confirmedRupees.toFixed(2)}`],
  ]);

  if (feed.unpricedCount > 0) {
    doc.text(
      `${feed.unpricedCount} of these ${feed.total} incidents could not be priced and are ` +
        'not included in either total. They are listed with an empty rupee column. ' +
        'They are not zero-value incidents.',
      { font: 'italic', size: 9 },
    );
  }

  doc.heading('By site');
  doc.table(
    [
      { header: 'Site', weight: 3 },
      { header: 'Incidents', weight: 1.2, align: 'right' },
      { header: 'Open', weight: 1, align: 'right' },
      { header: 'At risk (Rs.)', weight: 1.6, align: 'right' },
      { header: 'Confirmed (Rs.)', weight: 1.8, align: 'right' },
      { header: 'Unpriced', weight: 1.2, align: 'right' },
    ],
    siteExposure(feed).map((row) => [
      row.siteName,
      String(row.incidents),
      String(row.open),
      row.exposureRupees.toFixed(2),
      row.confirmedRupees.toFixed(2),
      String(row.unpriced),
    ]),
  );

  doc.heading('Incidents');
  doc.table(
    [
      { header: 'When', weight: 2 },
      { header: 'Site / till', weight: 2.4 },
      { header: 'Seen', weight: 0.8, align: 'right' },
      { header: 'Rung', weight: 0.8, align: 'right' },
      { header: 'Rs.', weight: 1.4, align: 'right' },
      { header: 'Basis', weight: 1.5 },
      { header: 'Status', weight: 1.4 },
      { header: 'Cashier', weight: 2 },
    ],
    all.map((incident) => [
      formatTimestamp(incident.at, context.utcOffsetMinutes),
      `${incident.siteName} / ${incident.tillId}`,
      String(incident.itemsSeen),
      String(incident.itemsScanned),
      incident.rupees === null ? 'not priced' : incident.rupees.toFixed(2),
      incident.rupeeBasis,
      incident.status,
      incident.cashierName ?? incident.cashierId ?? '',
    ]),
  );

  if (doc.droppedCharacters > 0) {
    doc.heading('A note on this file');
    doc.text(
      `${doc.droppedCharacters} characters in this report could not be drawn: the standard ` +
        'PDF fonts cover Latin only, so Malayalam names appear as question marks. ' +
        'Export the CSV instead when the names matter — it is UTF-8 and loses nothing.',
      { font: 'italic', size: 9 },
    );
  }
  return doc;
}

// --------------------------------------------------------------- attendance

export function attendanceCsv(
  days: readonly AttendanceDay[],
  context: ReportContext,
): string {
  return toCsv({
    headers: [
      'date',
      'site',
      'staff_id',
      'staff',
      'first_in',
      'last_out',
      'hours',
      'late_minutes',
      'status',
      'note',
    ],
    rows: days.map((day) => [
      day.date,
      day.siteId,
      day.staffId,
      day.staffName,
      formatTimestamp(day.firstIn, context.utcOffsetMinutes),
      formatTimestamp(day.lastOut, context.utcOffsetMinutes),
      day.hours,
      day.lateMinutes,
      day.status,
      day.note,
    ]),
  });
}

export function attendancePdf(
  days: readonly AttendanceDay[],
  context: ReportContext,
): PdfDocument {
  const doc = new PdfDocument({
    title: `${context.organisation} — attendance`,
    subtitle: windowLine(context),
    footer: `Veyviz Business · ${context.generatedBy}`,
  });
  const incomplete = days.filter((day) => day.hours === null && day.status !== 'absent').length;
  doc.keyValues([
    ['Rows', String(days.length)],
    ['Present', String(days.filter((day) => day.status === 'present').length)],
    ['Late', String(days.filter((day) => day.status === 'late').length)],
    ['Absent', String(days.filter((day) => day.status === 'absent').length)],
    ['Hours not computable', String(incomplete)],
  ]);
  if (incomplete > 0) {
    doc.text(
      `${incomplete} day(s) are missing a punch, so no hours figure is shown for them. ` +
        'They are deliberately blank rather than estimated: this column is multiplied ' +
        'by a wage.',
      { font: 'italic', size: 9 },
    );
  }
  doc.table(
    [
      { header: 'Date', weight: 1.4 },
      { header: 'Staff', weight: 2.4 },
      { header: 'Site', weight: 1.6 },
      { header: 'In', weight: 1.4 },
      { header: 'Out', weight: 1.4 },
      { header: 'Hours', weight: 1, align: 'right' },
      { header: 'Status', weight: 1.4 },
    ],
    days.map((day) => [
      day.date,
      day.staffName,
      day.siteId,
      formatTimestamp(day.firstIn, context.utcOffsetMinutes).slice(11),
      formatTimestamp(day.lastOut, context.utcOffsetMinutes).slice(11),
      day.hours === null ? '' : day.hours.toFixed(2),
      day.status,
    ]),
  );
  return doc;
}

// ----------------------------------------------------------------- footfall

export function footfallCsv(
  series: FootfallSeries,
  rows: readonly ConversionRow[],
  context: ReportContext,
): string {
  return toCsv({
    headers: [
      'site',
      'bucket_start_local',
      'entered',
      'exited',
      'occupancy_end',
      'transactions',
      'conversion',
      'rupees',
      'rupees_per_visitor',
    ],
    rows: series.buckets.map((bucket, index) => {
      const row = rows[index];
      return [
        series.siteId,
        formatTimestamp(bucket.startedAt, context.utcOffsetMinutes),
        bucket.entered,
        bucket.exited,
        bucket.occupancy,
        row?.transactions ?? null,
        row?.rate ?? null,
        row?.rupees ?? null,
        row?.rupeesPerVisitor ?? null,
      ];
    }),
  });
}

// ------------------------------------------------------------------ cameras

export function camerasCsv(cameras: readonly CameraHealth[], context: ReportContext): string {
  return toCsv({
    headers: [
      'site',
      'camera_id',
      'name',
      'verdict',
      'last_frame_local',
      'age_seconds',
      'fps',
      'required_fps',
      'inference_ms',
      'reason',
    ],
    rows: cameras.map((camera) => [
      camera.siteId,
      camera.cameraId,
      camera.name,
      camera.verdict,
      formatTimestamp(camera.lastFrameAt, context.utcOffsetMinutes),
      camera.ageMs === null ? null : Math.round(camera.ageMs / 1000),
      camera.fps,
      camera.requiredFps,
      camera.inferenceMs,
      camera.reason,
    ]),
  });
}
