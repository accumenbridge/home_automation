/**
 * Tokens. Plain data, no `react-native` import, so a test can read them.
 *
 * The palette is chosen for a phone held in Kerala daylight on the cheap
 * Android handsets a lot of this product's customers actually have: high
 * contrast, no thin grey-on-grey, and status colour never carrying meaning on
 * its own -- every dot and every pill has a word beside it, because a colour
 * alone fails a colour-blind customer and a bright window equally.
 */

export const colour = {
  background: '#f6f5f2',
  surface: '#ffffff',
  surfaceSunken: '#eceae5',
  border: '#d9d5cc',
  text: '#171512',
  textMuted: '#5c574e',
  /** Anything estimated. Deliberately not red: an estimate is not an error. */
  estimate: '#8a6a1f',
  estimateWash: '#fdf3dc',
  safety: '#a4271c',
  safetyWash: '#fbe9e7',
  money: '#8a5a00',
  moneyWash: '#fdf1de',
  info: '#1f5a7a',
  infoWash: '#e6f1f7',
  on: '#1d6b3f',
  onWash: '#e4f2e9',
  off: '#5c574e',
  offline: '#5c574e',
  offlineWash: '#e6e3dd',
  present: '#1d6b3f',
  passing: '#8a6a1f',
  fading: '#1f5a7a',
  absent: '#b4afa5',
  unknown: '#8b867c',
  /** The gauge's own ramp: safe, close to a boundary, past it. */
  gaugeTrack: '#e0ddd6',
  gaugeFill: '#1d6b3f',
  gaugeNear: '#b8860b',
  gaugeOver: '#a4271c',
  gaugeProjection: '#8a6a1f',
} as const;

export const space = {
  hair: 2,
  tight: 4,
  small: 8,
  medium: 12,
  large: 16,
  xlarge: 24,
} as const;

export const radius = {
  small: 6,
  medium: 10,
  large: 16,
  pill: 999,
} as const;

export const type = {
  display: 34,
  title: 22,
  heading: 17,
  body: 15,
  caption: 13,
} as const;

/** Minimum tap target. Below this a thumb misses, and a miss is a wrong room. */
export const TOUCH_TARGET = 44;

export type PresenceToneName = 'present' | 'passing' | 'fading' | 'absent' | 'unknown';

export function toneColour(tone: PresenceToneName): string {
  return colour[tone];
}
