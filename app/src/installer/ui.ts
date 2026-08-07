/**
 * Installer-mode presentation.
 *
 * A **light** palette, unlike the Business shell's, and that is not a taste
 * decision. An installer works in daylight, on a terrace, holding a phone at
 * arm's length above a distribution board, often through a screen protector
 * with plaster dust on it. Dark-on-light at high contrast and large type is
 * legible there; the dark theme is not.
 *
 * Everything else in here is wording. The installer's screens say what is
 * happening and what it means, in the words an installer would use to a
 * customer standing next to them — because the customer usually is.
 */

import type { SignalVerdict } from './types';
import type { Dependency } from './checklist';

export const palette = {
  bg: '#f6f7f9',
  surface: '#ffffff',
  line: '#d7dce3',
  text: '#11161d',
  textDim: '#57616f',
  accent: '#0b5cd5',
  ok: '#0a7c36',
  warn: '#a35c00',
  danger: '#b3261e',
  quiet: '#7a8492',
} as const;

export const verdictColour: Readonly<Record<SignalVerdict, string>> = {
  pass: palette.ok,
  marginal: palette.warn,
  fail: palette.danger,
};

export const verdictLabel: Readonly<Record<SignalVerdict, string>> = {
  pass: 'Pass',
  marginal: 'Marginal',
  fail: 'Fail — do not install here',
};

/**
 * What a dependency means, said out loud.
 *
 * The important half is that "needs the cloud" is described as *deferrable*
 * rather than as *failed*. An installer who cannot tell those apart will stand
 * in a hallway waiting for a router that is not coming today.
 */
export const dependencyLabel: Readonly<Record<Dependency, string>> = {
  none: 'Can be done now, with nothing but the module',
  hub: 'Needs the hub on the network — can be left for later',
  cloud: 'Needs the internet — can be left for later',
  mains: 'Needs the supply on',
};

export const dependencyColour: Readonly<Record<Dependency, string>> = {
  none: palette.ok,
  hub: palette.warn,
  cloud: palette.warn,
  mains: palette.warn,
};

/** The banner across the top of every installer screen. */
export function connectivityLine(reachability: {
  hub: boolean;
  cloud: boolean;
}): { text: string; tone: 'ok' | 'warn' } {
  if (reachability.hub && reachability.cloud) {
    return { text: 'Hub and internet both reachable. Everything sends immediately.', tone: 'ok' };
  }
  if (reachability.hub) {
    return {
      text:
        'Hub reachable, no internet. Everything works; only the cloud registration waits.',
      tone: 'ok',
    };
  }
  if (reachability.cloud) {
    return {
      text: 'Internet but no hub yet. Keep going — provisioning is saved on this phone.',
      tone: 'warn',
    };
  }
  return {
    text:
      'No hub and no internet. This is normal at this stage. Everything you do is saved ' +
      'on this phone and sent when there is a link.',
    tone: 'warn',
  };
}

/** dBm as a sentence, because -71 means nothing to most people. */
export function rssiSentence(dbm: number | null): string {
  if (dbm === null) {
    return 'No reading yet.';
  }
  if (dbm >= -67) {
    return `${dbm} dBm — good. This node will hold its link.`;
  }
  if (dbm >= -75) {
    return `${dbm} dBm — marginal. It will work today and drop in the rain.`;
  }
  return `${dbm} dBm — too weak. Do not install here.`;
}
