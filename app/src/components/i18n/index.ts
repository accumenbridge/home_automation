/**
 * `st()` -- the one function every shell string goes through.
 *
 * It is a strict superset of the core `t()`: a key the core catalogue owns is
 * handed straight to it (so `common.cancel`, `state.unknown` and every error
 * message stay in one place), and anything else is looked up in the shell
 * catalogue with the same substitution and the same never-blank guarantee.
 *
 * The reason a screen calls `st` rather than `t` is that `t` returns the key
 * itself for anything it does not know. That is the right behaviour for a
 * catalogue that owns every key it will ever be asked for; it is the wrong
 * behaviour for a caller that legitimately spans two catalogues, because
 * `home.title` rendered as "home.title" is a bug that ships. `st` looks in both
 * before giving up.
 */

import { getLocale, hasKey, t, type Locale, type MessageKey } from '../../i18n';
import { shellEn, type ShellCatalogue, type ShellKey } from './en';
import { shellMl } from './ml';

export { shellEn } from './en';
export { shellMl } from './ml';
export type { ShellCatalogue, ShellKey } from './en';

const SHELL: Readonly<Record<Locale, ShellCatalogue>> = { en: shellEn, ml: shellMl };

/** Every key the shell catalogue owns. */
export const SHELL_KEYS = Object.keys(shellEn) as ShellKey[];

export function hasShellKey(key: string): key is ShellKey {
  return Object.prototype.hasOwnProperty.call(shellEn, key);
}

export function shellCatalogue(locale: Locale = getLocale()): ShellCatalogue {
  return SHELL[locale];
}

export interface ShellTranslateOptions {
  /** Render one call in a locale other than the active one. */
  readonly locale?: Locale;
}

export type ShellParams = Readonly<Record<string, string | number>>;

/**
 * Translate a shell or core key.
 *
 * A `{placeholder}` with no matching parameter is left in the output verbatim,
 * exactly as the core `t` does: `Updated {time}` gets reported by whoever sees
 * it, and `Updated ` does not.
 */
export function st(
  key: ShellKey | MessageKey | string,
  params?: ShellParams,
  options: ShellTranslateOptions = {},
): string {
  const locale = options.locale ?? getLocale();
  if (hasKey(key)) {
    return t(key, params, { locale });
  }
  if (!hasShellKey(key)) {
    // Unknown in both catalogues. Ugly on screen and impossible to miss, which
    // is the same trade the core catalogue makes.
    return String(key);
  }
  const localised = SHELL[locale][key];
  const template = localised.length > 0 ? localised : shellEn[key];
  if (params === undefined) {
    return template;
  }
  return template.replace(/\{(\w+)\}/g, (whole, name: string) => {
    const value = params[name];
    return value === undefined ? whole : String(value);
  });
}

/** An `st` bound to one locale. Used to render a preview of the other one. */
export function shellTranslator(
  locale: Locale,
): (key: ShellKey | MessageKey | string, params?: ShellParams) => string {
  return (key, params) => st(key, params, { locale });
}

/**
 * A duration in minutes, as a person says it.
 *
 * `null` is "unknown", not "zero minutes": the battery runtime of an inverter
 * nobody has described is genuinely unknown, and a screen that printed "0 min"
 * for it would be telling the customer the house is about to go dark.
 */
export function formatMinutes(minutes: number | null, locale: Locale = getLocale()): string {
  if (minutes === null || !Number.isFinite(minutes) || minutes < 0) {
    return st('state.unknown', undefined, { locale });
  }
  const whole = Math.round(minutes);
  if (whole < 60) {
    return st('time.minutes', { value: whole }, { locale });
  }
  return st(
    'time.hoursMinutes',
    { hours: Math.floor(whole / 60), minutes: whole % 60 },
    { locale },
  );
}

/** Seconds, rendered through {@link formatMinutes}. */
export function formatSeconds(seconds: number | null, locale: Locale = getLocale()): string {
  if (seconds === null || !Number.isFinite(seconds)) {
    return st('state.unknown', undefined, { locale });
  }
  return formatMinutes(seconds / 60, locale);
}
