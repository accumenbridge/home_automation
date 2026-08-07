/**
 * Footfall, and the one number a shop owner actually wants from it.
 *
 * Counting people through a door is easy and, on its own, close to useless. The
 * figure that changes a decision is **conversion**: of the people who came in,
 * how many bought something. That is why this module takes the POS transaction
 * count as well, and why {@link conversion} refuses to divide when the footfall
 * for a bucket is zero — a conversion rate of "infinity" or "100 %" computed
 * off a broken counter is worse than a gap.
 *
 * Occupancy is carried forward across buckets and floored at zero. It drifts:
 * a door camera misses people, and there is no way to know by how much. The
 * floor is a deliberate lie in the honest direction (nobody believes a negative
 * number of customers), and {@link FootfallSeries.occupancyClamped} counts how
 * often it had to be applied, so a shop with a badly aimed door camera can be
 * spotted rather than quietly trusted.
 */

import type { FootfallBucket, FootfallCrossing } from './types';

export interface BucketOptions {
  readonly bucketMs: number;
  /** Inclusive window start, epoch ms. Buckets are aligned to it. */
  readonly from: number;
  /** Exclusive window end, epoch ms. */
  readonly to: number;
  /** Occupancy carried in from before the window. */
  readonly openingOccupancy?: number;
}

export const HOUR_MS = 3_600_000;

export interface FootfallSeries {
  readonly siteId: string;
  readonly buckets: readonly FootfallBucket[];
  readonly entered: number;
  readonly exited: number;
  /** Busiest bucket by entries, or `null` when nobody came in at all. */
  readonly peak: FootfallBucket | null;
  /** How many times running occupancy would have gone negative. */
  readonly occupancyClamped: number;
}

/**
 * Bucket one site's crossings.
 *
 * Crossings outside `[from, to)` are ignored rather than folded into the edge
 * buckets: an hour-by-hour chart whose first bar silently contains yesterday is
 * a chart that gets screenshotted into a WhatsApp group and argued about.
 */
export function bucketFootfall(
  siteId: string,
  crossings: readonly FootfallCrossing[],
  options: BucketOptions,
): FootfallSeries {
  const { bucketMs, from, to } = options;
  if (!(bucketMs > 0)) {
    throw new Error('bucketMs must be positive');
  }
  const count = Math.max(0, Math.ceil((to - from) / bucketMs));
  const entered = new Array<number>(count).fill(0);
  const exited = new Array<number>(count).fill(0);

  for (const crossing of crossings) {
    if (crossing.siteId !== siteId || crossing.at < from || crossing.at >= to) {
      continue;
    }
    const index = Math.floor((crossing.at - from) / bucketMs);
    if (index < 0 || index >= count) {
      continue;
    }
    if (crossing.direction === 'in') {
      entered[index] = (entered[index] ?? 0) + 1;
    } else {
      exited[index] = (exited[index] ?? 0) + 1;
    }
  }

  let occupancy = Math.max(0, options.openingOccupancy ?? 0);
  let clamped = 0;
  const buckets: FootfallBucket[] = [];
  for (let index = 0; index < count; index += 1) {
    const inCount = entered[index] ?? 0;
    const outCount = exited[index] ?? 0;
    const raw = occupancy + inCount - outCount;
    if (raw < 0) {
      clamped += 1;
    }
    occupancy = Math.max(0, raw);
    buckets.push({
      siteId,
      startedAt: from + index * bucketMs,
      durationMs: bucketMs,
      entered: inCount,
      exited: outCount,
      occupancy,
    });
  }

  const totalIn = buckets.reduce((total, bucket) => total + bucket.entered, 0);
  const totalOut = buckets.reduce((total, bucket) => total + bucket.exited, 0);
  const peak = buckets.reduce<FootfallBucket | null>((best, bucket) => {
    if (bucket.entered === 0) {
      return best;
    }
    return best === null || bucket.entered > best.entered ? bucket : best;
  }, null);

  return {
    siteId,
    buckets,
    entered: totalIn,
    exited: totalOut,
    peak,
    occupancyClamped: clamped,
  };
}

export interface ConversionRow {
  readonly startedAt: number;
  readonly durationMs: number;
  readonly entered: number;
  readonly transactions: number;
  /** `transactions / entered`, or `null` when nobody was counted in. */
  readonly rate: number | null;
  /** Rupees taken in the bucket, or `null` when not supplied. */
  readonly rupees: number | null;
  /** Rupees per visitor, or `null`. The figure a marketing spend is judged on. */
  readonly rupeesPerVisitor: number | null;
}

export interface TransactionTick {
  readonly at: number;
  readonly rupees: number;
}

/**
 * Conversion per bucket.
 *
 * A rate above 1 is possible and is not clamped: two people walking in together
 * and buying separately is a real Tuesday, and hiding it would hide a
 * miscounting door camera too.
 */
export function conversion(
  series: FootfallSeries,
  transactions: readonly TransactionTick[],
): readonly ConversionRow[] {
  return series.buckets.map((bucket) => {
    const end = bucket.startedAt + bucket.durationMs;
    const inBucket = transactions.filter((txn) => txn.at >= bucket.startedAt && txn.at < end);
    const rupees = inBucket.length === 0 ? null : round(sum(inBucket.map((t) => t.rupees)));
    return {
      startedAt: bucket.startedAt,
      durationMs: bucket.durationMs,
      entered: bucket.entered,
      transactions: inBucket.length,
      rate: bucket.entered > 0 ? round(inBucket.length / bucket.entered, 4) : null,
      rupees,
      rupeesPerVisitor:
        bucket.entered > 0 && rupees !== null ? round(rupees / bucket.entered, 2) : null,
    };
  });
}

/** Whole-window conversion. Same refusal to divide by nothing. */
export function overallConversion(
  series: FootfallSeries,
  transactions: readonly TransactionTick[],
): { readonly entered: number; readonly transactions: number; readonly rate: number | null } {
  const inWindow = transactions.filter((txn) => {
    const first = series.buckets[0];
    const last = series.buckets[series.buckets.length - 1];
    if (first === undefined || last === undefined) {
      return false;
    }
    return txn.at >= first.startedAt && txn.at < last.startedAt + last.durationMs;
  });
  return {
    entered: series.entered,
    transactions: inWindow.length,
    rate: series.entered > 0 ? round(inWindow.length / series.entered, 4) : null,
  };
}

function sum(values: readonly number[]): number {
  return values.reduce((total, value) => total + value, 0);
}

function round(value: number, decimals = 2): number {
  const factor = 10 ** decimals;
  return Math.round(value * factor) / factor;
}
