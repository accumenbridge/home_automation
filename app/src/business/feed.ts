/**
 * The multi-site incident feed.
 *
 * The screen this backs is the reason a chain owner opens the app at all, and
 * the design constraint is that it must be readable in the fifteen seconds
 * between two customers. So:
 *
 * * **Sites are the grouping, always.** An owner of six shops does not want a
 *   flat river of events; they want to know which branch is bleeding.
 * * **The default sort is money, not time.** A ₹6,000 non-scan from Tuesday
 *   outranks a ₹40 one from ten minutes ago. Time-ordering a loss feed is a
 *   design that optimises for the log and not for the reader.
 * * **Unpriced incidents sort last within their group but are never hidden.**
 *   They are the ones the integration cannot value yet, and burying them under
 *   a filter is how a shop discovers six months later that a whole till was
 *   never priced.
 */

import { isOpen } from './review';
import type { Incident, IncidentKind, IncidentStatus } from './types';

export type FeedSort = 'value' | 'newest' | 'confidence';

export interface FeedFilter {
  /** Empty means every site. */
  readonly siteIds?: readonly string[];
  readonly kinds?: readonly IncidentKind[];
  readonly statuses?: readonly IncidentStatus[];
  /** Inclusive epoch ms bounds. */
  readonly from?: number | null;
  readonly to?: number | null;
  /** Hide anything valued below this. Unpriced rows survive it — see below. */
  readonly minRupees?: number | null;
  /** Only rows still needing a person. */
  readonly openOnly?: boolean;
  /** Free text over site, till, cashier and kind. */
  readonly query?: string | null;
  readonly sort?: FeedSort;
}

export interface SiteGroup {
  readonly siteId: string;
  readonly siteName: string;
  readonly incidents: readonly Incident[];
  readonly openCount: number;
  /** Sum of `rupees` over rows that have one. */
  readonly exposureRupees: number;
  /** Sum of `confirmedRupees`. What goes in the report. */
  readonly confirmedRupees: number;
  /** How many rows in this group could not be priced. Shown next to the total. */
  readonly unpricedCount: number;
}

export interface Feed {
  readonly groups: readonly SiteGroup[];
  readonly total: number;
  readonly openCount: number;
  readonly exposureRupees: number;
  readonly confirmedRupees: number;
  readonly unpricedCount: number;
  /** The filter that produced this, echoed back for the chips row. */
  readonly filter: FeedFilter;
}

/**
 * Build the feed.
 *
 * Pure and synchronous: it runs against whatever the store already has, which
 * is what makes the feed usable while the phone is on a shop's terrible WiFi.
 */
export function buildFeed(incidents: readonly Incident[], filter: FeedFilter = {}): Feed {
  const matched = incidents.filter((incident) => matches(incident, filter));
  const sort = filter.sort ?? 'value';
  const byId = new Map<string, Incident[]>();
  const names = new Map<string, string>();
  for (const incident of matched) {
    names.set(incident.siteId, incident.siteName);
    const bucket = byId.get(incident.siteId);
    if (bucket === undefined) {
      byId.set(incident.siteId, [incident]);
    } else {
      bucket.push(incident);
    }
  }

  const groups: SiteGroup[] = [];
  for (const [siteId, rows] of byId) {
    rows.sort(comparator(sort));
    groups.push({
      siteId,
      siteName: names.get(siteId) ?? siteId,
      incidents: rows,
      openCount: rows.filter(isOpen).length,
      exposureRupees: sum(rows.map((row) => row.rupees)),
      confirmedRupees: sum(rows.map((row) => row.confirmedRupees)),
      unpricedCount: rows.filter((row) => row.rupees === null).length,
    });
  }
  // Worst branch first. A tie falls back to the name so the list does not
  // shuffle every time the app refreshes.
  groups.sort(
    (a, b) =>
      b.exposureRupees - a.exposureRupees ||
      b.openCount - a.openCount ||
      a.siteName.localeCompare(b.siteName),
  );

  return {
    groups,
    total: matched.length,
    openCount: matched.filter(isOpen).length,
    exposureRupees: sum(matched.map((row) => row.rupees)),
    confirmedRupees: sum(matched.map((row) => row.confirmedRupees)),
    unpricedCount: matched.filter((row) => row.rupees === null).length,
    filter,
  };
}

/** One row's fit against the filter. Exported so the tests can name it. */
export function matches(incident: Incident, filter: FeedFilter): boolean {
  if (filter.siteIds !== undefined && filter.siteIds.length > 0) {
    if (!filter.siteIds.includes(incident.siteId)) {
      return false;
    }
  }
  if (filter.kinds !== undefined && filter.kinds.length > 0) {
    if (!filter.kinds.includes(incident.kind)) {
      return false;
    }
  }
  if (filter.statuses !== undefined && filter.statuses.length > 0) {
    if (!filter.statuses.includes(incident.status)) {
      return false;
    }
  }
  if (filter.openOnly === true && !isOpen(incident)) {
    return false;
  }
  if (filter.from !== undefined && filter.from !== null && incident.at < filter.from) {
    return false;
  }
  if (filter.to !== undefined && filter.to !== null && incident.at > filter.to) {
    return false;
  }
  if (filter.minRupees !== undefined && filter.minRupees !== null) {
    // An unpriced row is not a cheap row. Filtering it out on a money threshold
    // would be treating `null` as `0`, which is the one thing rule 3 forbids.
    if (incident.rupees !== null && incident.rupees < filter.minRupees) {
      return false;
    }
  }
  const query = (filter.query ?? '').trim().toLowerCase();
  if (query.length > 0) {
    const haystack = [
      incident.siteName,
      incident.siteId,
      incident.tillId,
      incident.cashierName ?? '',
      incident.cashierId ?? '',
      incident.kind,
      incident.id,
    ]
      .join(' ')
      .toLowerCase();
    if (!haystack.includes(query)) {
      return false;
    }
  }
  return true;
}

function comparator(sort: FeedSort): (a: Incident, b: Incident) => number {
  switch (sort) {
    case 'newest':
      return (a, b) => b.at - a.at || a.id.localeCompare(b.id);
    case 'confidence':
      return (a, b) => b.confidence - a.confidence || b.at - a.at || a.id.localeCompare(b.id);
    case 'value':
    default:
      return (a, b) => {
        // Unpriced last, but present.
        if ((a.rupees === null) !== (b.rupees === null)) {
          return a.rupees === null ? 1 : -1;
        }
        return (b.rupees ?? 0) - (a.rupees ?? 0) || b.at - a.at || a.id.localeCompare(b.id);
      };
  }
}

function sum(values: readonly (number | null)[]): number {
  let total = 0;
  for (const value of values) {
    if (value !== null && Number.isFinite(value)) {
      total += value;
    }
  }
  return Math.round(total * 100) / 100;
}

// ------------------------------------------------------------- rollup rows

export interface SiteExposure {
  readonly siteId: string;
  readonly siteName: string;
  readonly incidents: number;
  readonly open: number;
  readonly exposureRupees: number;
  readonly confirmedRupees: number;
  readonly unpriced: number;
  /** Share of the chain's total exposure, 0..1. `0` when the chain total is 0. */
  readonly share: number;
}

/** The table at the top of the Business home screen. */
export function siteExposure(feed: Feed): readonly SiteExposure[] {
  const total = feed.exposureRupees;
  return feed.groups.map((group) => ({
    siteId: group.siteId,
    siteName: group.siteName,
    incidents: group.incidents.length,
    open: group.openCount,
    exposureRupees: group.exposureRupees,
    confirmedRupees: group.confirmedRupees,
    unpriced: group.unpricedCount,
    share: total > 0 ? Math.round((group.exposureRupees / total) * 1000) / 1000 : 0,
  }));
}

/**
 * Losses by cashier.
 *
 * Deliberately **confirmed only**. An unreviewed feed ranked by cashier is a
 * list of people the machine suspects, and putting that on a screen before a
 * human has looked at any of it is how this product ends up in a tribunal.
 */
export function cashierRanking(
  incidents: readonly Incident[],
): readonly { cashierId: string; cashierName: string; confirmed: number; rupees: number }[] {
  const rows = new Map<string, { cashierName: string; confirmed: number; rupees: number }>();
  for (const incident of incidents) {
    if (incident.status !== 'confirmed' || incident.cashierId === null) {
      continue;
    }
    const existing = rows.get(incident.cashierId) ?? {
      cashierName: incident.cashierName ?? incident.cashierId,
      confirmed: 0,
      rupees: 0,
    };
    existing.confirmed += 1;
    existing.rupees += incident.confirmedRupees ?? 0;
    rows.set(incident.cashierId, existing);
  }
  return [...rows.entries()]
    .map(([cashierId, row]) => ({
      cashierId,
      cashierName: row.cashierName,
      confirmed: row.confirmed,
      rupees: Math.round(row.rupees * 100) / 100,
    }))
    .sort((a, b) => b.rupees - a.rupees || b.confirmed - a.confirmed || a.cashierName.localeCompare(b.cashierName));
}
