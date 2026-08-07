/**
 * Translation and formatting.
 *
 * Small on purpose. There is no ICU message parser, no plural engine and no
 * async catalogue loading, because two locales and a hundred and change keys do
 * not need any of it -- and a phone client that ships a message-format compiler
 * for that is a phone client with a slower cold start on the cheap Android
 * handsets a lot of this product's customers actually have.
 *
 * What it does guarantee:
 *
 * * {@link t} never throws and never returns an empty string. A key with no
 *   translation falls back to English; a key that does not exist at all comes
 *   back as itself. A blank label is a bug that looks like a design decision,
 *   and neither QA nor a customer will report it as one.
 * * Numbers are grouped the Indian way -- 1,00,000, not 100,000 -- in both
 *   locales, because that is what a KSEB bill and a bank statement look like.
 */

import { en, type Catalogue, type MessageKey } from './en';
import { ml } from './ml';

export type { Catalogue, MessageKey } from './en';
export { en } from './en';
export { ml } from './ml';

export type Locale = 'en' | 'ml';

export const LOCALES: readonly Locale[] = ['en', 'ml'];

const CATALOGUES: Readonly<Record<Locale, Catalogue>> = { en, ml };

/** BCP 47 tag per locale, used for number and date formatting. */
const INTL_TAG: Readonly<Record<Locale, string>> = {
  en: 'en-IN',
  ml: 'ml-IN',
};

export type LocaleListener = (locale: Locale) => void;

let current: Locale = 'en';
const listeners = new Set<LocaleListener>();

export function getLocale(): Locale {
  return current;
}

export function setLocale(locale: Locale): void {
  if (!LOCALES.includes(locale) || locale === current) {
    return;
  }
  current = locale;
  for (const listener of [...listeners]) {
    listener(current);
  }
}

export function onLocaleChange(listener: LocaleListener): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/**
 * Pick a locale from the device's preference list.
 *
 * Matches on the primary subtag, so `ml`, `ml-IN` and `ml-Mlym-IN` all land on
 * Malayalam. Anything unrecognised falls through to the next preference and
 * finally to English -- a device set to Hindi gets English, which is a language
 * this app has, rather than a half-translated Malayalam it does not.
 */
export function resolveLocale(preferences: readonly string[]): Locale {
  for (const tag of preferences) {
    const primary = tag.toLowerCase().split(/[-_]/)[0];
    if (primary === 'ml') {
      return 'ml';
    }
    if (primary === 'en') {
      return 'en';
    }
  }
  return 'en';
}

export function catalogue(locale: Locale = current): Catalogue {
  return CATALOGUES[locale];
}

export function hasKey(key: string): key is MessageKey {
  return Object.prototype.hasOwnProperty.call(en, key);
}

export interface TranslateOptions {
  /** Override the active locale for this one call. */
  locale?: Locale;
}

/**
 * Translate, with `{placeholder}` substitution.
 *
 * A placeholder with no matching parameter is left in the string verbatim. That
 * is deliberate: `Updated {time}` on screen is an obvious bug that gets
 * reported, and `Updated ` is one that does not.
 */
export function t(
  key: MessageKey | string,
  params?: Readonly<Record<string, string | number>>,
  options: TranslateOptions = {},
): string {
  const locale = options.locale ?? current;
  let template: string | undefined;
  if (hasKey(key)) {
    const localised = CATALOGUES[locale][key];
    template = localised.length > 0 ? localised : en[key];
  }
  if (template === undefined || template.length === 0) {
    // An unknown key. Returning it is ugly on screen and impossible to miss,
    // which is the point.
    return String(key);
  }
  if (params === undefined) {
    return template;
  }
  return template.replace(/\{(\w+)\}/g, (whole, name: string) => {
    const value = params[name];
    return value === undefined ? whole : String(value);
  });
}

/** A `t` bound to one locale. Handy for rendering a preview of the other one. */
export function translator(locale: Locale): (
  key: MessageKey | string,
  params?: Readonly<Record<string, string | number>>,
) => string {
  return (key, params) => t(key, params, { locale });
}

// ------------------------------------------------------------------ numbers

function intlTag(locale: Locale): string {
  return INTL_TAG[locale];
}

/**
 * Format a number for display.
 *
 * `null` -- which is how an unmeasurable reading arrives from the hub, see rule
 * 3 in `docs/architecture.md` -- renders as "Unknown", never as `0` and never
 * as an empty cell.
 */
export function formatNumber(
  value: number | null,
  options: { decimals?: number; locale?: Locale } = {},
): string {
  const locale = options.locale ?? current;
  if (value === null || !Number.isFinite(value)) {
    return t('state.unknown', undefined, { locale });
  }
  const decimals = options.decimals ?? 0;
  try {
    return new Intl.NumberFormat(intlTag(locale), {
      minimumFractionDigits: decimals,
      maximumFractionDigits: decimals,
    }).format(value);
  } catch {
    // An engine with no ICU data for this tag. Better a plain number than a
    // crash on a customer's phone.
    return value.toFixed(decimals);
  }
}

/** Rupees, grouped the Indian way. Money is always shown in rupees, never kWh. */
export function formatRupees(value: number | null, locale: Locale = current): string {
  if (value === null || !Number.isFinite(value)) {
    return t('state.unknown', undefined, { locale });
  }
  return t('unit.rupees', { value: formatNumber(value, { decimals: 0, locale }) }, { locale });
}

/** A measured quantity with its unit, or "Unknown". */
export function formatUnit(
  unitKey: Extract<MessageKey, `unit.${string}`>,
  value: number | null,
  options: { decimals?: number; locale?: Locale } = {},
): string {
  const locale = options.locale ?? current;
  if (value === null || !Number.isFinite(value)) {
    return t('state.unknown', undefined, { locale });
  }
  return t(unitKey, { value: formatNumber(value, { ...options, locale }) }, { locale });
}

// -------------------------------------------------------------------- dates

/** Wall-clock time, e.g. `21:14`. Used for "last heard from the house at …". */
export function formatTime(value: Date | number | null, locale: Locale = current): string {
  if (value === null) {
    return t('state.unknown', undefined, { locale });
  }
  const date = typeof value === 'number' ? new Date(value) : value;
  if (Number.isNaN(date.getTime())) {
    return t('state.unknown', undefined, { locale });
  }
  try {
    return new Intl.DateTimeFormat(intlTag(locale), {
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    }).format(date);
  } catch {
    const hh = String(date.getHours()).padStart(2, '0');
    const mm = String(date.getMinutes()).padStart(2, '0');
    return `${hh}:${mm}`;
  }
}
