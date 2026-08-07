/**
 * Five tabs, and what each one is allowed to shout about.
 *
 * The badge rules are the interesting part. A badge is a claim on somebody's
 * attention, and a tab bar with a permanent red dot on it is a tab bar whose
 * dots mean nothing -- which is exactly the state that hides the leak alert
 * behind the fridge alert. So:
 *
 * * **Home** badges only SAFETY alerts. Money does not wake anybody up; that is
 *   the hub's own tiering (`AlertTier` in `hub/veyviz_agent/types.py`) arriving
 *   on a screen.
 * * **Energy** badges only a boundary the hub has actually warned about --
 *   which it does only when the *lower* bound of the projection clears the
 *   cliff, not when a month merely started hot.
 * * **Rooms** badges suggestions, because they are questions waiting for an
 *   answer and nothing happens until one is given.
 * * **Health** and **Guardian** badge flagged findings and wet sensors.
 *
 * Everything here is pure data over the shell document, so the badge policy can
 * be read and argued with in one place instead of being spread over five
 * screens.
 */

import { st } from '../components/i18n';
import type { Locale } from '../i18n';
import type { ShellData } from '../screens/shell/types';

export type TabId = 'home' | 'energy' | 'rooms' | 'health' | 'guardian';

export interface TabDescriptor {
  readonly id: TabId;
  /** Catalogue key. Never a literal -- the tab bar is translated too. */
  readonly labelKey: string;
  /** A glyph, not a word. Icons carry no language and need no translation. */
  readonly glyph: string;
}

export const TABS: readonly TabDescriptor[] = [
  { id: 'home', labelKey: 'nav.home', glyph: '⌂' },
  { id: 'energy', labelKey: 'nav.energy', glyph: '⚡' },
  { id: 'rooms', labelKey: 'nav.rooms', glyph: '▦' },
  { id: 'health', labelKey: 'nav.health', glyph: '♡' },
  { id: 'guardian', labelKey: 'nav.guardian', glyph: '⚑' },
];

export const DEFAULT_TAB: TabId = 'home';

export function tabLabel(tab: TabDescriptor, locale?: Locale): string {
  return st(tab.labelKey, undefined, locale === undefined ? {} : { locale });
}

/** How many things on this tab are asking for a person. Zero shows no badge. */
export function badgeCount(id: TabId, data: ShellData): number {
  switch (id) {
    case 'home':
      return data.alerts.filter((alert) => alert.tier === 'safety').length;
    case 'energy':
      return data.tariff.warnedBoundaries.length;
    case 'rooms':
      return data.suggestions.length;
    case 'health':
      return data.health.appliances.reduce(
        (total, appliance) =>
          total +
          appliance.deviations.filter(
            (deviation) =>
              deviation.flagged &&
              !Object.prototype.hasOwnProperty.call(
                data.health.dismissed,
                `${appliance.name}:${deviation.metric}`,
              ),
          ).length,
        0,
      );
    case 'guardian':
      // A leak whose valve was not shut is still running water. It is the one
      // badge on this bar that means "now".
      return data.guardian.leaks.filter((leak) => !leak.mainShut).length;
    default:
      return 0;
  }
}
