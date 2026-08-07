/**
 * Attendance, from punches that are not always complete.
 *
 * The honest part of this module is what it refuses to do. A staff member who
 * punched in at 09:04 and never punched out did not work zero hours and did not
 * work until closing. Their `hours` is `null` and their status is
 * `incomplete`, and the row carries a note saying which punch is missing — the
 * same rule the devices follow when a sensor leaves its valid domain.
 *
 * That matters here more than anywhere else in the Business shell, because this
 * number is multiplied by a wage. A guessed shift length is a guessed pay slip.
 */

import type { AttendanceDay, AttendancePunch, AttendanceStatus, Shift } from './types';

export interface AttendanceOptions {
  /**
   * Site-local UTC offset in minutes, used to decide which calendar day a
   * punch belongs to. Injected rather than read from the device: a regional
   * manager in Dubai looking at a Kochi shop must see Kochi's days.
   */
  readonly utcOffsetMinutes: number;
  /**
   * Two punches in the same direction closer together than this are the same
   * event seen twice — a badge double-tap, or the vision line-crossing rule
   * firing on a person who stepped back. Debounced rather than counted.
   */
  readonly debounceMs?: number;
  /**
   * A shift longer than this cannot be real; it is a missing punch-out
   * followed by the next day's punch-in. Reported as `incomplete`, not as a
   * nineteen-hour day.
   */
  readonly maxShiftMs?: number;
}

export const DEFAULT_DEBOUNCE_MS = 60_000;
export const DEFAULT_MAX_SHIFT_MS = 14 * 60 * 60 * 1000;

/**
 * Roll punches up into one row per person per site-local day.
 *
 * Pure and deterministic. `shifts` is optional: with no roster there is no such
 * thing as late, and `lateMinutes` stays `null` rather than becoming `0`.
 */
export function computeAttendance(
  punches: readonly AttendancePunch[],
  shifts: readonly Shift[],
  options: AttendanceOptions,
): readonly AttendanceDay[] {
  const debounceMs = options.debounceMs ?? DEFAULT_DEBOUNCE_MS;
  const maxShiftMs = options.maxShiftMs ?? DEFAULT_MAX_SHIFT_MS;
  const offsetMs = options.utcOffsetMinutes * 60_000;

  const shiftIndex = new Map<string, Shift>();
  for (const shift of shifts) {
    shiftIndex.set(`${shift.siteId}|${shift.staffId}|${shift.date}`, shift);
  }

  const byDay = new Map<string, AttendancePunch[]>();
  const names = new Map<string, string>();
  for (const punch of [...punches].sort((a, b) => a.at - b.at)) {
    const date = localDate(punch.at, offsetMs);
    const key = `${punch.siteId}|${punch.staffId}|${date}`;
    names.set(punch.staffId, punch.staffName);
    const bucket = byDay.get(key);
    if (bucket === undefined) {
      byDay.set(key, [punch]);
    } else {
      const last = bucket[bucket.length - 1]!;
      if (last.direction === punch.direction && punch.at - last.at < debounceMs) {
        continue;
      }
      bucket.push(punch);
    }
  }

  const days: AttendanceDay[] = [];
  for (const [key, dayPunches] of byDay) {
    const [siteId = '', staffId = '', date = ''] = key.split('|');
    const ins = dayPunches.filter((punch) => punch.direction === 'in');
    const outs = dayPunches.filter((punch) => punch.direction === 'out');
    const firstIn = ins.length > 0 ? ins[0]!.at : null;
    const lastOut = outs.length > 0 ? outs[outs.length - 1]!.at : null;
    const shift = shiftIndex.get(`${siteId}|${staffId}|${date}`) ?? null;

    let hours: number | null = null;
    let note: string | null = null;
    let status: AttendanceStatus;

    if (firstIn === null) {
      status = 'incomplete';
      note = 'punched out with no punch in';
    } else if (lastOut === null) {
      status = 'incomplete';
      note = 'no punch out. Hours are not shown rather than guessed.';
    } else if (lastOut <= firstIn) {
      status = 'incomplete';
      note = 'punch out is not after punch in';
    } else if (lastOut - firstIn > maxShiftMs) {
      status = 'incomplete';
      note = 'span longer than a shift can be. A punch out is probably missing.';
    } else {
      hours = Math.round(((lastOut - firstIn) / 3_600_000) * 100) / 100;
      status = 'present';
    }

    let lateMinutes: number | null = null;
    if (shift !== null && firstIn !== null) {
      const dueAt = dayStart(date, offsetMs) + shift.startMinute * 60_000;
      const late = Math.round((firstIn - dueAt) / 60_000);
      lateMinutes = late;
      if (status === 'present' && late > shift.graceMinutes) {
        status = 'late';
        note = `${late} minutes after the rostered ${formatMinute(shift.startMinute)} start`;
      }
    }

    days.push({
      staffId,
      staffName: names.get(staffId) ?? staffId,
      siteId,
      date,
      firstIn,
      lastOut,
      hours,
      lateMinutes,
      status,
      note,
    });
  }

  // Anyone rostered who never appeared. Absence is only knowable from a roster:
  // with no shift there is nothing to be absent from, and no row is emitted.
  for (const shift of shifts) {
    const key = `${shift.siteId}|${shift.staffId}|${shift.date}`;
    if (byDay.has(key)) {
      continue;
    }
    days.push({
      staffId: shift.staffId,
      staffName: names.get(shift.staffId) ?? shift.staffId,
      siteId: shift.siteId,
      date: shift.date,
      firstIn: null,
      lastOut: null,
      hours: null,
      lateMinutes: null,
      status: 'absent',
      note: 'rostered, no punch of any kind',
    });
  }

  days.sort(
    (a, b) =>
      a.date.localeCompare(b.date) ||
      a.siteId.localeCompare(b.siteId) ||
      a.staffName.localeCompare(b.staffName),
  );
  return days;
}

export interface AttendanceSummary {
  readonly staffId: string;
  readonly staffName: string;
  readonly siteId: string;
  readonly daysPresent: number;
  readonly daysLate: number;
  readonly daysAbsent: number;
  readonly daysIncomplete: number;
  /** Total of the days that have a number. Days with `null` hours are excluded. */
  readonly hours: number;
  /** How many days were excluded from `hours`. Printed beside it, always. */
  readonly hoursMissingDays: number;
}

export function summariseAttendance(
  days: readonly AttendanceDay[],
): readonly AttendanceSummary[] {
  const rows = new Map<string, AttendanceSummary>();
  for (const day of days) {
    const key = `${day.siteId}|${day.staffId}`;
    const current: AttendanceSummary = rows.get(key) ?? {
      staffId: day.staffId,
      staffName: day.staffName,
      siteId: day.siteId,
      daysPresent: 0,
      daysLate: 0,
      daysAbsent: 0,
      daysIncomplete: 0,
      hours: 0,
      hoursMissingDays: 0,
    };
    rows.set(key, {
      ...current,
      daysPresent: current.daysPresent + (day.status === 'present' ? 1 : 0),
      daysLate: current.daysLate + (day.status === 'late' ? 1 : 0),
      daysAbsent: current.daysAbsent + (day.status === 'absent' ? 1 : 0),
      daysIncomplete: current.daysIncomplete + (day.status === 'incomplete' ? 1 : 0),
      hours: Math.round((current.hours + (day.hours ?? 0)) * 100) / 100,
      hoursMissingDays:
        current.hoursMissingDays + (day.hours === null && day.status !== 'absent' ? 1 : 0),
    });
  }
  return [...rows.values()].sort(
    (a, b) => a.siteId.localeCompare(b.siteId) || a.staffName.localeCompare(b.staffName),
  );
}

// ------------------------------------------------------------------ helpers

/** `YYYY-MM-DD` in site-local time. */
export function localDate(epochMs: number, offsetMs: number): string {
  const shifted = new Date(epochMs + offsetMs);
  const year = shifted.getUTCFullYear();
  const month = String(shifted.getUTCMonth() + 1).padStart(2, '0');
  const day = String(shifted.getUTCDate()).padStart(2, '0');
  return `${year}-${month}-${day}`;
}

/** Epoch ms of local midnight for a `YYYY-MM-DD`. */
export function dayStart(date: string, offsetMs: number): number {
  return Date.parse(`${date}T00:00:00Z`) - offsetMs;
}

function formatMinute(minute: number): string {
  const hh = String(Math.floor(minute / 60)).padStart(2, '0');
  const mm = String(minute % 60).padStart(2, '0');
  return `${hh}:${mm}`;
}
