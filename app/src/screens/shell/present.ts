/**
 * Numbers into text, and intents into controls. **The only place either
 * happens.**
 *
 * WHY THE ESTIMATE SUFFIX LIVES HERE AND NOWHERE ELSE
 * --------------------------------------------------
 * `hub/veyviz_agent/types.py` pairs every `Reading` with a `Confidence`, and
 * the reason is not tidiness: during an inverter outage the meters cannot
 * measure voltage or power at all, so every watt and every rupee on the screen
 * is worked out from current alone at an assumed 230 V. A customer shown "₹412
 * today" who later gets a bill for ₹530 has been lied to by an app that had the
 * information to know better.
 *
 * So {@link money}, {@link quantity} and friends are the only functions that
 * turn a {@link Measured} into a string, and an `estimated` confidence *always*
 * comes back wrapped in `value.estimated.suffix`. There is deliberately no
 * `formatRupees(x.value)` anywhere in a screen: the test greps for it.
 *
 * WHY CONTROLS ARE BUILT HERE TOO
 * -------------------------------
 * `ConnectionStatus.canControl` is the one flag a control widget reads, and it
 * is false while offline, while connecting, and on a link whose heartbeat has
 * stopped. {@link control} is the only constructor of a {@link ControlView}, so
 * "disabled when offline" is one line of code with one test on it rather than
 * a convention twenty tiles are each expected to remember.
 */

import { formatNumber, formatRupees, formatTime, formatUnit, getLocale, type Locale, type MessageKey } from '../../i18n';
import { st, type ShellParams } from '../../components/i18n';
import type { ConnectionStatus } from '../../connection/types';
import type {
  ConfidenceLevel,
  ConfirmView,
  ControlView,
  HouseModeName,
  Measured,
  RoomStateName,
  ShellCommand,
  ShellData,
  ValueView,
} from './types';

/**
 * What every screen model is built from.
 *
 * The connection status is not optional and it is not a detail: a screen
 * rendered without it would have to decide for itself whether its controls
 * work, and five screens deciding that separately is five chances to get it
 * wrong.
 */
export interface ScreenInput {
  readonly data: ShellData;
  readonly status: ConnectionStatus;
  readonly locale?: Locale;
  /**
   * Epoch milliseconds, for the one thing on these screens that counts down: a
   * manual hold's remaining time. Injected rather than read from the host
   * clock, so a test can stand a minute before a hold expires without waiting
   * a minute -- the same reason `src/connection/clock.ts` exists.
   */
  readonly now?: number;
}

export interface PresentOptions {
  readonly locale?: Locale;
}

function pick(options: PresentOptions | undefined): Locale {
  return options?.locale ?? getLocale();
}

/**
 * The status to render before a client exists.
 *
 * `offline` with `canControl: false`, which is the only honest answer for an
 * app that has not connected to anything yet -- and the reason
 * `ConnectionState` has no `connecting`: while the app is connecting, controls
 * must behave exactly as they do when offline.
 */
export function offlineStatus(since = 0): ConnectionStatus {
  return {
    state: 'offline',
    since,
    endpoint: null,
    latencyMs: null,
    withinLocalBudget: null,
    canControl: false,
    reason: 'starting',
    lastError: null,
    attempt: 0,
    retryAt: null,
  };
}

/** The note that goes under a figure, or `null` when it needs none. */
function noteFor(confidence: ConfidenceLevel, locale: Locale): string | null {
  if (confidence === 'estimated') {
    return st('value.estimated.detail', undefined, { locale });
  }
  if (confidence === 'unknown') {
    return st('value.unknown.detail', undefined, { locale });
  }
  return null;
}

/**
 * Wrap a rendered figure in its qualifier when it is an estimate.
 *
 * Deliberately a suffix on the same string rather than a separate badge field:
 * a layout can put a badge on the other side of a card, and one that does turns
 * an estimate back into a fact.
 */
export function qualify(text: string, confidence: ConfidenceLevel, locale: Locale): string {
  if (confidence !== 'estimated') {
    return text;
  }
  return st('value.estimated.suffix', { value: text }, { locale });
}

function view(text: string, confidence: ConfidenceLevel, locale: Locale): ValueView {
  return {
    text: qualify(text, confidence, locale),
    confidence,
    estimated: confidence === 'estimated',
    note: noteFor(confidence, locale),
  };
}

/** Rupees. `null` renders "Unknown", never `₹0`. */
export function money(
  value: number | null,
  confidence: ConfidenceLevel = 'measured',
  options?: PresentOptions,
): ValueView {
  const locale = pick(options);
  if (value === null || !Number.isFinite(value)) {
    return view(st('state.unknown', undefined, { locale }), 'unknown', locale);
  }
  return view(formatRupees(value, locale), confidence, locale);
}

/** A {@link Measured} in rupees. The confidence comes with the number. */
export function moneyOf(measured: Measured, options?: PresentOptions): ValueView {
  return money(measured.value, measured.confidence, options);
}

/** A quantity with a unit key from the core catalogue. */
export function quantity(
  unitKey: Extract<MessageKey, `unit.${string}`>,
  measured: Measured,
  options: PresentOptions & { decimals?: number } = {},
): ValueView {
  const locale = pick(options);
  if (measured.value === null) {
    return view(st('state.unknown', undefined, { locale }), 'unknown', locale);
  }
  const decimals = options.decimals ?? 0;
  return view(formatUnit(unitKey, measured.value, { decimals, locale }), measured.confidence, locale);
}

/** A bare number -- units of electricity, a count of days. */
export function amount(
  value: number | null,
  confidence: ConfidenceLevel = 'measured',
  options: PresentOptions & { decimals?: number } = {},
): ValueView {
  const locale = pick(options);
  if (value === null || !Number.isFinite(value)) {
    return view(st('state.unknown', undefined, { locale }), 'unknown', locale);
  }
  return view(formatNumber(value, { decimals: options.decimals ?? 0, locale }), confidence, locale);
}

/** `21:14`, from the hub's ISO-8601. Unparseable input is "Unknown". */
export function clockTime(iso: string | null, options?: PresentOptions): string {
  const locale = pick(options);
  if (iso === null) {
    return st('state.unknown', undefined, { locale });
  }
  const parsed = new Date(iso);
  return formatTime(Number.isNaN(parsed.getTime()) ? null : parsed, locale);
}

// ------------------------------------------------------------------- labels

const HOUSE_MODE_KEYS: Readonly<Record<HouseModeName, string>> = {
  home_awake: 'home.mode.home_awake',
  home_asleep: 'home.mode.home_asleep',
  away: 'home.mode.away',
  vacant: 'home.mode.vacant',
  unknown: 'home.mode.unknown',
};

export function houseModeLabel(mode: HouseModeName, options?: PresentOptions): string {
  return st(HOUSE_MODE_KEYS[mode], undefined, { locale: pick(options) });
}

const ROOM_STATE_KEYS: Readonly<Record<RoomStateName, string>> = {
  occupied: 'rooms.presence.occupied',
  transient: 'rooms.presence.transient',
  grace: 'rooms.presence.grace',
  empty: 'rooms.presence.empty',
  unknown: 'rooms.presence.unknown',
};

export function roomStateLabel(state: RoomStateName, options?: PresentOptions): string {
  return st(ROOM_STATE_KEYS[state], undefined, { locale: pick(options) });
}

/**
 * The dot beside a room name.
 *
 * `transient` is its own tone rather than being folded into `occupied`, because
 * somebody crossing the living room to reach the kitchen is not an occupant --
 * `RoomState` in the hub makes the same distinction for the same reason.
 */
export type PresenceTone = 'present' | 'passing' | 'fading' | 'absent' | 'unknown';

export function presenceTone(state: RoomStateName): PresenceTone {
  switch (state) {
    case 'occupied':
      return 'present';
    case 'transient':
      return 'passing';
    case 'grace':
      return 'fading';
    case 'empty':
      return 'absent';
    default:
      return 'unknown';
  }
}

/** On / Off / Unknown for a switch whose state may not be known. */
export function onOffLabel(on: boolean | null, options?: PresentOptions): string {
  const locale = pick(options);
  if (on === null) {
    return st('state.unknown', undefined, { locale });
  }
  return st(on ? 'state.on' : 'state.off', undefined, { locale });
}

// ----------------------------------------------------------------- controls

export interface ControlRequest {
  readonly id: string;
  /** A shell or core catalogue key. Never a literal. */
  readonly labelKey: string;
  readonly labelParams?: ShellParams;
  readonly status: ConnectionStatus;
  readonly command: ShellCommand | null;
  /**
   * A reason this control cannot be used that has nothing to do with the
   * connection -- no entity to command, a device the hub says is gone. Stated
   * as a catalogue key, and it wins over the offline message because it is the
   * more specific truth.
   */
  readonly unavailableKey?: string;
  readonly unavailableParams?: ShellParams;
  readonly confirm?: ConfirmView | null;
  readonly locale?: Locale;
}

/**
 * Build a control.
 *
 * `enabled` is false unless the connection layer says a command sent now would
 * be delivered now **and** there is a command to send. Nothing else can make it
 * true, and no screen sets the field itself.
 */
export function control(request: ControlRequest): ControlView {
  const locale = request.locale ?? getLocale();
  const label = st(request.labelKey, request.labelParams, { locale });
  if (request.unavailableKey !== undefined) {
    return {
      id: request.id,
      label,
      enabled: false,
      disabledReason: st(request.unavailableKey, request.unavailableParams, { locale }),
      command: null,
      confirm: null,
    };
  }
  if (request.command === null) {
    return {
      id: request.id,
      label,
      enabled: false,
      disabledReason: st('error.bad-key', undefined, { locale }),
      command: null,
      confirm: null,
    };
  }
  if (!request.status.canControl) {
    return {
      id: request.id,
      label,
      enabled: false,
      // The core catalogue's wording, which says controls are off *because*
      // the app is offline rather than because the button is broken.
      disabledReason: st('control.disabled', undefined, { locale }),
      command: request.command,
      confirm: request.confirm ?? null,
    };
  }
  return {
    id: request.id,
    label,
    enabled: true,
    disabledReason: null,
    command: request.command,
    confirm: request.confirm ?? null,
  };
}

/** A confirmation dialogue, fully translated. */
export function confirmation(
  titleKey: string,
  bodyKey: string,
  confirmKey: string,
  options: PresentOptions & { params?: ShellParams } = {},
): ConfirmView {
  const locale = pick(options);
  return {
    title: st(titleKey, options.params, { locale }),
    body: st(bodyKey, options.params, { locale }),
    confirmLabel: st(confirmKey, options.params, { locale }),
    cancelLabel: st('common.cancel', undefined, { locale }),
  };
}

/**
 * The banner across the top of every screen, or `null` when there is nothing
 * to say.
 *
 * Three connection states, three answers, and `local` is the silent one -- a
 * banner that is always there is a banner nobody reads.
 */
export function connectionBanner(
  status: ConnectionStatus,
  options?: PresentOptions,
): { readonly tone: 'offline' | 'remote'; readonly text: string } | null {
  const locale = pick(options);
  if (status.state === 'offline') {
    return { tone: 'offline', text: st('shell.offline.banner', undefined, { locale }) };
  }
  if (status.state === 'remote') {
    return { tone: 'remote', text: st('shell.remote.banner', undefined, { locale }) };
  }
  return null;
}
