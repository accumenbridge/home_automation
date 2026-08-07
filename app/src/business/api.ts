/**
 * Where Business data comes from, and the seam that lets it come from a test.
 *
 * {@link BusinessApi} is a port. {@link RestBusinessApi} implements it over the
 * app's existing {@link RestClient} — the same client, the same token, the same
 * endpoint function that follows the app from the LAN to the tunnel, and the
 * same refusal to carry a control command (see `src/api/rest.ts`).
 *
 * The readers below do what `src/api/client.ts` does for the house endpoints:
 * translate the hub's snake_case wire shapes into the app's types **once**, so
 * that a rename on the hub is a compile error in one file rather than four
 * blank tiles. Every reader defaults conservatively, and every field that can
 * be genuinely unknown reads back as `null` rather than as a zero.
 */

import {
  asArray,
  asEpochMs,
  asNullableNumber,
  asNullableString,
  asNumber,
  asOneOf,
  asRecord,
  asString,
} from '../api/coerce';
import type { RestClient } from '../api/rest';
import type {
  AttendancePunch,
  BusinessSite,
  CameraReport,
  FootfallCrossing,
  Incident,
  IncidentStatus,
  ItemPassEvent,
  PosLineItem,
  PosTransaction,
  ReviewEntry,
  RupeeBasis,
  Shift,
} from './types';
import type { ReviewAction } from './types';

// `asEpochMs` reads Business timestamps and is re-exported so that this
// module's public surface did not shrink when the implementation moved into
// the shared `src/api/coerce.ts`.
export { asEpochMs } from '../api/coerce';

/** Epoch-ms window. Every list endpoint takes one; none of them takes "all". */
export interface Window {
  readonly from: number;
  readonly to: number;
}

export interface ReviewPost {
  readonly incidentId: string;
  readonly action: ReviewAction;
  readonly actor: string;
  readonly note: string | null;
  readonly at: number;
}

export interface BusinessApi {
  sites(): Promise<BusinessSite[]>;
  incidents(window: Window, siteIds?: readonly string[]): Promise<Incident[]>;
  /** The two raw feeds, for a phone that wants to correlate locally. */
  itemPasses(window: Window, siteIds?: readonly string[]): Promise<ItemPassEvent[]>;
  posTransactions(window: Window, siteIds?: readonly string[]): Promise<PosTransaction[]>;
  punches(window: Window, siteIds?: readonly string[]): Promise<AttendancePunch[]>;
  shifts(window: Window, siteIds?: readonly string[]): Promise<Shift[]>;
  footfall(window: Window, siteIds?: readonly string[]): Promise<FootfallCrossing[]>;
  cameras(siteIds?: readonly string[]): Promise<CameraReport[]>;
  postReview(review: ReviewPost): Promise<Incident>;
}

export class RestBusinessApi implements BusinessApi {
  private readonly rest: RestClient;

  constructor(rest: RestClient) {
    this.rest = rest;
  }

  async sites(): Promise<BusinessSite[]> {
    const body = await this.rest.get('/business/sites');
    return asArray(body['sites']).map(readSite).sort((a, b) => a.name.localeCompare(b.name));
  }

  async incidents(window: Window, siteIds?: readonly string[]): Promise<Incident[]> {
    const body = await this.rest.get(`/business/incidents${query(window, siteIds)}`);
    return asArray(body['incidents']).map(readIncident);
  }

  async itemPasses(window: Window, siteIds?: readonly string[]): Promise<ItemPassEvent[]> {
    const body = await this.rest.get(`/business/item-passes${query(window, siteIds)}`);
    return asArray(body['passes']).map(readPass);
  }

  async posTransactions(
    window: Window,
    siteIds?: readonly string[],
  ): Promise<PosTransaction[]> {
    const body = await this.rest.get(`/business/pos${query(window, siteIds)}`);
    return asArray(body['transactions']).map(readTransaction);
  }

  async punches(window: Window, siteIds?: readonly string[]): Promise<AttendancePunch[]> {
    const body = await this.rest.get(`/business/attendance${query(window, siteIds)}`);
    return asArray(body['punches']).map(readPunch);
  }

  async shifts(window: Window, siteIds?: readonly string[]): Promise<Shift[]> {
    const body = await this.rest.get(`/business/shifts${query(window, siteIds)}`);
    return asArray(body['shifts']).map(readShift);
  }

  async footfall(window: Window, siteIds?: readonly string[]): Promise<FootfallCrossing[]> {
    const body = await this.rest.get(`/business/footfall${query(window, siteIds)}`);
    return asArray(body['crossings']).map(readCrossing);
  }

  async cameras(siteIds?: readonly string[]): Promise<CameraReport[]> {
    const suffix =
      siteIds === undefined || siteIds.length === 0
        ? ''
        : `?sites=${encodeURIComponent(siteIds.join(','))}`;
    const body = await this.rest.get(`/business/cameras${suffix}`);
    return asArray(body['cameras']).map(readCamera);
  }

  async postReview(review: ReviewPost): Promise<Incident> {
    const body = await this.rest.post(
      `/business/incidents/${encodeURIComponent(review.incidentId)}/review`,
      {
        action: review.action,
        actor: review.actor,
        note: review.note,
        at: new Date(review.at).toISOString(),
      },
    );
    return readIncident(body['incident']);
  }
}

function query(window: Window, siteIds?: readonly string[]): string {
  const parts = [`from=${Math.floor(window.from)}`, `to=${Math.ceil(window.to)}`];
  if (siteIds !== undefined && siteIds.length > 0) {
    parts.push(`sites=${encodeURIComponent(siteIds.join(','))}`);
  }
  return `?${parts.join('&')}`;
}

// ------------------------------------------------------------------ readers

export function readSite(raw: unknown): BusinessSite {
  const record = asRecord(raw);
  return {
    id: asString(record['id'], ''),
    name: asString(record['name'], asString(record['id'], 'unnamed site')),
    city: asNullableString(record['city']),
    timezone: asString(record['timezone'], 'Asia/Kolkata'),
    tills: asArray(record['tills']).map((till) => String(till)),
    cameras: asArray(record['cameras']).map((camera) => String(camera)),
    medianItemRupees: asNullableNumber(record['median_item_rupees']),
  };
}

export function readIncident(raw: unknown): Incident {
  const record = asRecord(raw);
  const itemsSeen = asNumber(record['items_seen'], 0);
  const itemsScanned = asNumber(record['items_scanned'], 0);
  return {
    id: asString(record['id'], ''),
    siteId: asString(record['site_id'], ''),
    siteName: asString(record['site_name'], asString(record['site_id'], '')),
    kind: asString(record['kind'], 'non_scan'),
    at: asEpochMs(record['at']),
    tillId: asString(record['till_id'], ''),
    cameraId: asNullableString(record['camera_id']),
    clipId: asNullableString(record['clip_id']),
    itemsSeen,
    itemsScanned,
    unscannedCount: asNumber(
      record['unscanned'],
      Math.max(0, itemsSeen - itemsScanned),
    ),
    rupees: asNullableNumber(record['rupees']),
    rupeeBasis: asRupeeBasis(record['rupee_basis']),
    confidence: asNumber(record['confidence'], 0),
    posTransactionId: asNullableString(record['pos_transaction_id']),
    cashierId: asNullableString(record['cashier_id']),
    cashierName: asNullableString(record['cashier_name']),
    status: asStatus(record['status']),
    confirmedRupees: asNullableNumber(record['confirmed_rupees']),
    review: asArray(record['review']).map(readReviewEntry),
  };
}

function readReviewEntry(raw: unknown): ReviewEntry {
  const record = asRecord(raw);
  return {
    at: asEpochMs(record['at']),
    actor: asString(record['actor'], 'unknown'),
    action: asString(record['action'], 'claim') as ReviewAction,
    note: asNullableString(record['note']),
    fromStatus: asStatus(record['from_status']),
    toStatus: asStatus(record['to_status']),
  };
}

export function readPass(raw: unknown): ItemPassEvent {
  const record = asRecord(raw);
  return {
    id: asString(record['id'], asString(record['event_id'], '')),
    siteId: asString(record['site_id'], ''),
    tillId: asString(record['till_id'], ''),
    cameraId: asString(record['camera_id'], ''),
    trackId: asNumber(record['track_id'], -1),
    at: asEpochMs(record['at'] ?? record['wall_ts']),
    confidence: asNumber(record['score'] ?? record['confidence'], 0),
    clipId: asNullableString(record['clip_id']),
  };
}

export function readTransaction(raw: unknown): PosTransaction {
  const record = asRecord(raw);
  const lines = asArray(record['lines']).map(readLine);
  return {
    id: asString(record['id'], ''),
    siteId: asString(record['site_id'], ''),
    tillId: asString(record['till_id'], ''),
    cashierId: asNullableString(record['cashier_id']),
    cashierName: asNullableString(record['cashier_name']),
    openedAt: asEpochMs(record['opened_at']),
    closedAt: asEpochMs(record['closed_at']),
    lines,
    totalRupees: asNumber(
      record['total_rupees'],
      lines.reduce((total, line) => total + line.rupees, 0),
    ),
  };
}

function readLine(raw: unknown): PosLineItem {
  const record = asRecord(raw);
  return {
    sku: asString(record['sku'], ''),
    description: asString(record['description'], ''),
    quantity: asNumber(record['quantity'], 1),
    rupees: asNumber(record['rupees'], 0),
    at: asEpochMs(record['at']),
    voided: record['voided'] === true,
  };
}

export function readPunch(raw: unknown): AttendancePunch {
  const record = asRecord(raw);
  return {
    staffId: asString(record['staff_id'], ''),
    staffName: asString(record['staff_name'], asString(record['staff_id'], '')),
    siteId: asString(record['site_id'], ''),
    at: asEpochMs(record['at']),
    direction: record['direction'] === 'out' ? 'out' : 'in',
    source:
      record['source'] === 'vision' || record['source'] === 'manual'
        ? (record['source'] as 'vision' | 'manual')
        : 'badge',
  };
}

export function readShift(raw: unknown): Shift {
  const record = asRecord(raw);
  return {
    staffId: asString(record['staff_id'], ''),
    siteId: asString(record['site_id'], ''),
    date: asString(record['date'], ''),
    startMinute: asNumber(record['start_minute'], 0),
    endMinute: asNumber(record['end_minute'], 0),
    graceMinutes: asNumber(record['grace_minutes'], 10),
  };
}

export function readCrossing(raw: unknown): FootfallCrossing {
  const record = asRecord(raw);
  return {
    siteId: asString(record['site_id'], ''),
    at: asEpochMs(record['at']),
    direction: record['direction'] === 'out' ? 'out' : 'in',
  };
}

export function readCamera(raw: unknown): CameraReport {
  const record = asRecord(raw);
  return {
    cameraId: asString(record['camera_id'], asString(record['id'], '')),
    siteId: asString(record['site_id'], ''),
    name: asString(record['name'], asString(record['camera_id'], '')),
    lastFrameAt: record['last_frame_at'] === null || record['last_frame_at'] === undefined
      ? null
      : asEpochMs(record['last_frame_at']),
    fps: asNullableNumber(record['fps']),
    requiredFps: asNumber(record['required_fps'], 8),
    rtspReachable:
      record['rtsp_reachable'] === undefined || record['rtsp_reachable'] === null
        ? null
        : record['rtsp_reachable'] === true,
    inferenceMs: asNullableNumber(record['inference_ms']),
  };
}

// --------------------------------------------------- domain-specific coercion
//
// The general readers (`asRecord`, `asString`, `asNullableNumber` and the rest)
// live in `src/api/coerce.ts` and are shared with the consumer shell. Only the
// two Business enums are here, because only Business has them.

function asStatus(value: unknown): IncidentStatus {
  // `new` is the cautious fallback: an incident whose status this build does
  // not recognise is one that still needs a person to look at it. Falling back
  // to `dismissed` would silently retire it.
  return asOneOf<IncidentStatus>(
    value,
    ['new', 'in_review', 'confirmed', 'dismissed', 'escalated'],
    'new',
  );
}

function asRupeeBasis(value: unknown): RupeeBasis {
  // `unpriced` is the cautious fallback, and it travels with `rupees: null`
  // rather than with a zero. A rupee figure whose derivation this build cannot
  // name is a figure nobody can defend in front of the person it accuses.
  return asOneOf<RupeeBasis>(
    value,
    ['basket_mean', 'site_median', 'pos_exact', 'unpriced'],
    'unpriced',
  );
}
