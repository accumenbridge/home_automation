/**
 * Presentation constants and the small formatting decisions the screens share.
 *
 * Kept out of the `.tsx` files so that the parts worth testing — what colour a
 * verdict is, what a `null` rupee value reads as — can be exercised by
 * `npx jest` without a renderer, and so that two screens cannot drift on what
 * "confirmed" looks like.
 */

import { formatNumber, formatRupees, t } from '../i18n';
import type { CameraVerdict, Incident, IncidentStatus } from './types';

export const palette = {
  bg: '#0d1117',
  surface: '#161b22',
  surfaceAlt: '#1c2129',
  line: '#2b313b',
  text: '#e6edf3',
  textDim: '#9aa4b1',
  accent: '#1f6feb',
  danger: '#f85149',
  warn: '#d29922',
  ok: '#3fb950',
  quiet: '#6e7681',
} as const;

export const statusColour: Readonly<Record<IncidentStatus, string>> = {
  new: palette.danger,
  in_review: palette.warn,
  escalated: palette.danger,
  confirmed: palette.accent,
  dismissed: palette.quiet,
};

export const statusLabel: Readonly<Record<IncidentStatus, string>> = {
  new: 'Needs a look',
  in_review: 'Being reviewed',
  escalated: 'Escalated',
  confirmed: 'Confirmed loss',
  dismissed: 'Dismissed',
};

export const verdictColour: Readonly<Record<CameraVerdict, string>> = {
  ok: palette.ok,
  degraded: palette.warn,
  blind: palette.danger,
  offline: palette.danger,
  unknown: palette.quiet,
};

export const verdictLabel: Readonly<Record<CameraVerdict, string>> = {
  ok: 'Watching',
  degraded: 'Unreliable',
  blind: 'Not analysing',
  offline: 'Offline',
  unknown: 'Never seen a frame',
};

/**
 * The rupee figure for a tile.
 *
 * `null` is the case this function exists for: it renders as "Not priced", not
 * as ₹0 and not as an empty string. A blank cell in a money column reads as
 * zero to everybody who has ever used a spreadsheet.
 */
export function incidentValueLabel(incident: Incident): string {
  if (incident.rupees === null) {
    return 'Not priced';
  }
  return formatRupees(incident.rupees);
}

/** Why the figure is what it is, in the words shown under it. */
export function basisLabel(incident: Incident): string {
  switch (incident.rupeeBasis) {
    case 'basket_mean':
      return `average item value in this basket × ${incident.unscannedCount}`;
    case 'site_median':
      return `this shop's median item value × ${incident.unscannedCount} (the basket had no priced lines)`;
    case 'pos_exact':
      return 'the exact line the till later voided';
    case 'unpriced':
    default:
      return 'nothing in the POS export could price these items';
  }
}

/** "6 seen, 4 rung, 2 walked out". The sentence the whole product is about. */
export function countsLabel(incident: Incident): string {
  return (
    `${formatNumber(incident.itemsSeen)} seen · ` +
    `${formatNumber(incident.itemsScanned)} rung · ` +
    `${formatNumber(incident.unscannedCount)} unaccounted`
  );
}

/** How long ago, in words. `null` reads as the i18n "Unknown", never "0m". */
export function agoLabel(epochMs: number | null, now: number): string {
  if (epochMs === null) {
    return t('state.unknown');
  }
  const seconds = Math.max(0, Math.round((now - epochMs) / 1000));
  if (seconds < 60) {
    return `${seconds}s ago`;
  }
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) {
    return `${minutes}m ago`;
  }
  const hours = Math.round(minutes / 60);
  if (hours < 48) {
    return `${hours}h ago`;
  }
  return `${Math.round(hours / 24)}d ago`;
}

/** Confidence as a percentage band, because 0.6231 means nothing to a manager. */
export function confidenceLabel(confidence: number): string {
  const percent = Math.round(confidence * 100);
  if (percent >= 85) {
    return `Clear view (${percent}%)`;
  }
  if (percent >= 65) {
    return `Reasonable view (${percent}%)`;
  }
  return `Poor view (${percent}%) — watch the clip before deciding`;
}
