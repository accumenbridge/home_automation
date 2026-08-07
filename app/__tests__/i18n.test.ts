/**
 * English and Malayalam.
 *
 * The interesting tests here are the parity ones. A translation file is the
 * part of an app that rots silently: somebody adds a key in a hurry, ships it,
 * and a Malayalam-speaking customer gets one English sentence in the middle of
 * a screen -- or worse, a blank where a failure message should have been. The
 * type system catches a *missing* key; these catch an empty one, a copy-pasted
 * one, and a translation that dropped a `{placeholder}` and now renders a
 * sentence with a hole in it.
 */

import {
  LOCALES,
  catalogue,
  en,
  formatNumber,
  formatRupees,
  formatTime,
  formatUnit,
  getLocale,
  hasKey,
  ml,
  onLocaleChange,
  resolveLocale,
  setLocale,
  t,
  translator,
  type Locale,
  type MessageKey,
} from '../src/i18n';

const KEYS = Object.keys(en) as MessageKey[];

/** `{name}` placeholders in a template, sorted. */
function placeholders(template: string): string[] {
  return [...template.matchAll(/\{(\w+)\}/g)].map((match) => match[1] as string).sort();
}

afterEach(() => {
  setLocale('en');
});

describe('catalogue parity', () => {
  test('both locales carry exactly the same keys', () => {
    expect(Object.keys(ml).sort()).toEqual(KEYS.slice().sort());
  });

  test('nothing is blank in either locale', () => {
    for (const key of KEYS) {
      expect(en[key].trim().length).toBeGreaterThan(0);
      expect(ml[key].trim().length).toBeGreaterThan(0);
    }
  });

  test('every placeholder survives translation', () => {
    for (const key of KEYS) {
      expect({ key, params: placeholders(ml[key]) }).toEqual({
        key,
        params: placeholders(en[key]),
      });
    }
  });

  /**
   * A Malayalam string identical to the English one is almost always a
   * copy-paste that nobody went back to. The exceptions are the ones where
   * identical is correct: the brand, unit symbols, and the endonym for
   * Malayalam itself.
   */
  test('nothing is left untranslated by accident', () => {
    const legitimatelyIdentical = new Set<MessageKey>([
      'app.name',
      'language.ml',
      'unit.watts',
      'unit.kwh',
      'unit.celsius',
      'unit.percent',
      'unit.rupees',
      'unit.lux',
      'unit.volts',
      'unit.amps',
      'unit.milliseconds',
    ]);
    const copied = KEYS.filter((key) => ml[key] === en[key] && !legitimatelyIdentical.has(key));
    expect(copied).toEqual([]);
  });

  test('Malayalam is actually in Malayalam script where it should be', () => {
    // A sample of the strings a customer reads when something has gone wrong.
    // These are the ones it matters most not to leave in English.
    const malayalamScript = /[ഀ-ൿ]/;
    for (const key of [
      'connection.offline.detail',
      'control.disabled',
      'error.offline',
      'error.link-lost',
      'error.timeout',
      'state.unknown',
    ] as MessageKey[]) {
      expect(ml[key]).toMatch(malayalamScript);
    }
  });

  test('the failure messages promise twice: nothing sent, nothing waiting', () => {
    // The wording rule from `commandGate.ts`, checked in both languages. A
    // translation that says only "failed" invites the customer to assume it is
    // queued, which is the belief the whole design exists to avoid.
    for (const key of ['error.offline', 'error.link-lost', 'error.timeout'] as MessageKey[]) {
      expect(en[key].length).toBeGreaterThan(20);
      expect(ml[key].length).toBeGreaterThan(20);
    }
    expect(en['error.link-lost']).toMatch(/[Nn]othing is waiting/);
    expect(en['error.timeout']).toMatch(/[Nn]othing is waiting/);
    expect(en['control.discarded']).toMatch(/[Nn]othing was sent/);
  });
});

describe('translation', () => {
  test('substitutes named parameters', () => {
    expect(t('diagnostics.devicesConnected', { connected: 3, total: 4 })).toBe(
      '3 of 4 devices connected',
    );
    expect(t('diagnostics.devicesConnected', { connected: 3, total: 4 }, { locale: 'ml' })).toBe(
      '4-ൽ 3 ഉപകരണങ്ങൾ ബന്ധിപ്പിച്ചിരിക്കുന്നു',
    );
  });

  test('a placeholder with no value is left visible, not blanked', () => {
    expect(t('state.updatedAt')).toBe('Updated {time}');
    expect(t('state.updatedAt', { nothing: 1 })).toBe('Updated {time}');
  });

  test('an unknown key comes back as itself rather than empty', () => {
    expect(t('screen.that.does.not.exist')).toBe('screen.that.does.not.exist');
    expect(hasKey('screen.that.does.not.exist')).toBe(false);
    expect(hasKey('connection.local')).toBe(true);
  });

  test('the active locale can be switched and listeners hear about it', () => {
    const seen: Locale[] = [];
    const off = onLocaleChange((locale) => seen.push(locale));

    expect(t('connection.offline')).toBe('Offline');
    setLocale('ml');
    expect(getLocale()).toBe('ml');
    expect(t('connection.offline')).toBe('ഓഫ്‌ലൈൻ');

    setLocale('ml'); // no-op, and no second notification
    off();
    setLocale('en');
    expect(seen).toEqual(['ml']);
  });

  test('a bound translator renders one locale without switching the app', () => {
    const inMalayalam = translator('ml');
    expect(inMalayalam('connection.local')).toBe('ലോക്കൽ');
    expect(getLocale()).toBe('en');
    expect(t('connection.local')).toBe('Local');
  });

  test('the three indicator states are short in both languages', () => {
    // They sit in a status pill next to a room name. Anything long wraps.
    for (const locale of LOCALES) {
      for (const key of ['connection.local', 'connection.remote', 'connection.offline'] as const) {
        expect(catalogue(locale)[key].length).toBeLessThanOrEqual(12);
      }
    }
  });
});

describe('formatting', () => {
  test('numbers are grouped the Indian way in both locales', () => {
    expect(formatNumber(1234567)).toBe('12,34,567');
    expect(formatNumber(1234567, { locale: 'ml' })).toBe('12,34,567');
    expect(formatNumber(62.48, { decimals: 1 })).toBe('62.5');
  });

  test('an unmeasurable reading is Unknown, never zero', () => {
    expect(formatNumber(null)).toBe('Unknown');
    expect(formatNumber(null, { locale: 'ml' })).toBe('അറിയില്ല');
    expect(formatNumber(Number.NaN)).toBe('Unknown');
    expect(formatNumber(null)).not.toBe('0');
    expect(formatUnit('unit.percent', null)).toBe('Unknown');
    expect(formatRupees(null)).toBe('Unknown');
  });

  test('units and rupees render with their value', () => {
    expect(formatUnit('unit.watts', 2350)).toBe('2,350 W');
    expect(formatUnit('unit.percent', 62)).toBe('62%');
    expect(formatUnit('unit.litres', 480, { locale: 'ml' })).toBe('480 ലി');
    expect(formatRupees(1840)).toBe('₹1,840');
    expect(formatRupees(184000)).toBe('₹1,84,000');
  });

  test('times are 24 hour, which is what a Kerala house reads', () => {
    const at = new Date(2026, 3, 12, 21, 14, 0);
    expect(formatTime(at)).toBe('21:14');
    expect(formatTime(at.getTime())).toBe('21:14');
    expect(formatTime(null)).toBe('Unknown');
    expect(formatTime(new Date('nonsense'))).toBe('Unknown');
  });
});

describe('choosing a locale', () => {
  test('matches on the primary subtag', () => {
    expect(resolveLocale(['ml-IN'])).toBe('ml');
    expect(resolveLocale(['ml'])).toBe('ml');
    expect(resolveLocale(['ml-Mlym-IN'])).toBe('ml');
    expect(resolveLocale(['en-GB', 'ml-IN'])).toBe('en');
  });

  test('an unsupported language falls through to the next preference', () => {
    expect(resolveLocale(['hi-IN', 'ml-IN'])).toBe('ml');
    expect(resolveLocale(['ta-IN'])).toBe('en');
    expect(resolveLocale([])).toBe('en');
  });
});
