/**
 * Rooms: one card per room, and the things a person actually does in one.
 *
 * THE MANUAL HOLD IS THE POINT OF THIS SCREEN
 * -------------------------------------------
 * Three flips of a wall switch inside the detection window raise a hold on that
 * channel, and while it is up the house leaves the channel alone -- see
 * `RelayChannel.set_hold` in `sim/devices/base.py` and `is_held` in
 * `hub/veyviz_agent/rules.py`. It is the customer's "stop touching this", and
 * it is invisible: the light simply stops behaving, and nothing on the wall
 * explains why. So the hold gets a pill, with the time left on it and a button
 * that ends it.
 *
 * The pill never invents that time. A device publishes the hold as a boolean
 * and nothing else; when the hub has not sent an expiry, the pill says "until
 * someone releases it" rather than counting down from a number nobody measured.
 *
 * THE DRY-MODE SUGGESTION IS ADVICE, NOT AUTOMATION
 * ------------------------------------------------
 * A Kerala evening at 27 °C and 80 % RH is uncomfortable because of the water,
 * not the heat, and an air conditioner asked to cool it runs its compressor
 * against a wall. Dry mode feels better and costs less. The suggestion appears
 * on that condition and nothing else, and pressing it is the only thing that
 * changes the unit -- the app holds no policy, per `docs/architecture.md`.
 */

import { getLocale } from '../../i18n';
import { formatSeconds, st } from '../../components/i18n';
import {
  confirmation,
  connectionBanner,
  control,
  onOffLabel,
  presenceTone,
  quantity,
  roomStateLabel,
  type PresenceTone,
  type ScreenInput,
} from '../shell/present';
import { allOffCommands } from '../home/model';
import type {
  AcView,
  ControlView,
  HoldView,
  RoomView,
  SuggestionView,
  ValueView,
} from '../shell/types';

/** Above this relative humidity, the room's problem is water, not heat. */
export const DRY_MODE_MIN_RH = 65;
/** Above this indoor temperature it is genuinely hot and cooling is right. */
export const DRY_MODE_MAX_INDOOR_C = 29;
/** One press of the setpoint control. */
export const SETPOINT_STEP_C = 1;
/** The range a household unit will accept. */
export const SETPOINT_MIN_C = 16;
export const SETPOINT_MAX_C = 30;

export interface ToggleRowView {
  readonly key: string;
  readonly label: string;
  readonly on: boolean | null;
  readonly stateLabel: string;
  readonly available: boolean;
  readonly essential: boolean;
  readonly control: ControlView;
}

export interface HoldPillView {
  readonly key: string;
  readonly label: string;
  readonly target: string;
  readonly remainingLabel: string;
  /** False when the hub sent no expiry. The pill says so instead of counting. */
  readonly hasDeadline: boolean;
  readonly explain: string;
  readonly release: ControlView;
}

export interface AcCardView {
  readonly title: string;
  readonly unit: string;
  readonly feelsLike: ValueView;
  readonly feelsLikeLabel: string;
  readonly indoorLabel: string;
  readonly setpointLabel: string;
  readonly preferredLabel: string | null;
  readonly power: ControlView;
  readonly warmer: ControlView;
  readonly cooler: ControlView;
  /** Non-null only when the room is humid rather than hot. */
  readonly drySuggestion: { readonly text: string; readonly control: ControlView } | null;
  readonly pendingText: string | null;
  readonly unverifiedText: string | null;
}

export interface RoomCardView {
  readonly room: string;
  readonly stateLabel: string;
  readonly tone: PresenceTone;
  readonly toggles: readonly ToggleRowView[];
  readonly togglesEmptyText: string;
  readonly holds: readonly HoldPillView[];
  readonly ac: AcCardView | null;
  readonly temperature: ValueView | null;
  readonly humidity: ValueView | null;
}

export interface SuggestionCardView {
  readonly id: string;
  readonly title: string;
  readonly explanation: string;
  readonly evidenceLabel: string;
  readonly nothingHappensText: string;
  readonly accept: ControlView;
  readonly dismiss: ControlView;
}

export interface RoomsModel {
  readonly title: string;
  readonly banner: ReturnType<typeof connectionBanner>;
  /** Pinned, so it is reachable without scrolling past four rooms. */
  readonly allOff: ControlView;
  readonly rooms: readonly RoomCardView[];
  readonly suggestions: {
    readonly title: string;
    readonly cards: readonly SuggestionCardView[];
    readonly emptyText: string;
  };
}

export function buildRoomsModel(input: ScreenInput): RoomsModel {
  const locale = input.locale ?? getLocale();
  const options = { locale };
  const commands = allOffCommands(input);
  return {
    title: st('rooms.title', undefined, options),
    banner: connectionBanner(input.status, options),
    allOff: control({
      id: 'rooms.allOff',
      labelKey: 'rooms.allOff',
      status: input.status,
      command: commands.length === 0 ? null : { kind: 'batch', commands },
      ...(commands.length === 0 ? { unavailableKey: 'rooms.switches.empty' } : {}),
      confirm: confirmation(
        'rooms.allOff.confirm.title',
        'rooms.allOff.confirm.body',
        'rooms.allOff.confirm.ok',
        { locale },
      ),
      locale,
    }),
    rooms: input.data.rooms.map((room) => roomCard(room, input)),
    suggestions: {
      title: st('rooms.suggestions.title', undefined, options),
      cards: input.data.suggestions.map((suggestion) => suggestionCard(suggestion, input)),
      emptyText: st('rooms.suggestions.empty', undefined, options),
    },
  };
}

function roomCard(room: RoomView, input: ScreenInput): RoomCardView {
  const locale = input.locale ?? getLocale();
  const options = { locale };
  return {
    room: room.room,
    stateLabel: roomStateLabel(room.state, options),
    tone: presenceTone(room.state),
    toggles: room.switches.map((entry) => ({
      key: entry.key,
      label: entry.label,
      on: entry.on,
      stateLabel: onOffLabel(entry.on, options),
      available: entry.available,
      essential: entry.essential,
      control: control({
        id: `rooms.toggle:${entry.key}`,
        labelKey: entry.on === true ? 'state.off' : 'state.on',
        status: input.status,
        command: entry.key === '' ? null : { kind: 'switch', key: entry.key, on: entry.on !== true },
        ...(entry.available ? {} : { unavailableKey: 'error.device-offline' }),
        locale,
      }),
    })),
    togglesEmptyText: st('rooms.switches.empty', undefined, options),
    holds: room.holds.filter((hold) => hold.active).map((hold) => holdPill(hold, input)),
    ac: room.ac === null ? null : acCard(room.ac, input),
    temperature: room.temperatureC === null ? null : quantity('unit.celsius', room.temperatureC, { ...options, decimals: 1 }),
    humidity: room.humidityPct === null ? null : quantity('unit.percent', room.humidityPct, options),
  };
}

/** Seconds left on a hold, or `null` when the hub did not say when it ends. */
export function holdRemainingSeconds(hold: HoldView, now: number): number | null {
  if (hold.until === null) {
    return null;
  }
  const until = new Date(hold.until).getTime();
  if (Number.isNaN(until)) {
    return null;
  }
  return Math.max(0, (until - now) / 1000);
}

function holdPill(hold: HoldView, input: ScreenInput): HoldPillView {
  const locale = input.locale ?? getLocale();
  const options = { locale };
  const remaining = holdRemainingSeconds(hold, input.now ?? Date.now());
  return {
    key: hold.key,
    label: st('rooms.hold.title', undefined, options),
    target: hold.target,
    remainingLabel:
      remaining === null
        ? st('rooms.hold.untilReleased', undefined, options)
        : st('rooms.hold.remaining', { time: formatSeconds(remaining, locale) }, options),
    hasDeadline: remaining !== null,
    explain: st('rooms.hold.explain', undefined, options),
    release: control({
      id: `rooms.hold.release:${hold.key}`,
      labelKey: 'rooms.hold.release',
      status: input.status,
      // Releasing a hold is writing `false` to the hold channel itself. It
      // does not touch the relay: a light that was on stays on, and the house
      // is simply allowed to have an opinion about it again.
      command: hold.key === '' ? null : { kind: 'switch', key: hold.key, on: false },
      locale,
    }),
  };
}

/**
 * Whether this room wants drying rather than cooling.
 *
 * Both readings must be known. A humid room with no thermometer is not a case
 * for advice, it is a case for saying nothing.
 */
export function wantsDryMode(ac: AcView): boolean {
  const rh = ac.humidityPct.value;
  const indoor = ac.indoorC.value;
  if (rh === null || indoor === null) {
    return false;
  }
  if (ac.power === false) {
    return false;
  }
  if (ac.mode === 'dry') {
    return false;
  }
  return rh >= DRY_MODE_MIN_RH && indoor <= DRY_MODE_MAX_INDOOR_C;
}

function acCard(ac: AcView, input: ScreenInput): AcCardView {
  const locale = input.locale ?? getLocale();
  const options = { locale };
  const key = ac.key;
  const feelsLike = quantity('unit.celsius', ac.heatIndexC, { ...options, decimals: 1 });
  const setpoint = ac.setpointC;
  const unavailable = key === null ? { unavailableKey: 'error.no-such-entity' } : {};

  return {
    title: st('rooms.ac.title', undefined, options),
    unit: ac.unit,
    feelsLike,
    // The heat index is a formula over temperature and humidity, not a
    // thermometer reading, so it arrives ESTIMATED and prints as one.
    feelsLikeLabel: st('rooms.ac.feelsLike', { value: feelsLike.text }, options),
    indoorLabel: st(
      'rooms.ac.indoor',
      { value: quantity('unit.celsius', ac.indoorC, { ...options, decimals: 1 }).text },
      options,
    ),
    setpointLabel:
      setpoint === null
        ? st('rooms.ac.setpoint.unknown', undefined, options)
        : st(
            'rooms.ac.setpoint',
            { value: quantity('unit.celsius', { value: setpoint, confidence: 'measured', unit: '°C' }, options).text },
            options,
          ),
    preferredLabel:
      ac.preferredSetpointC.value === null
        ? null
        : st(
            'rooms.ac.preferred',
            { value: quantity('unit.celsius', ac.preferredSetpointC, options).text },
            options,
          ),
    power: control({
      id: `rooms.ac.power:${ac.unit}`,
      labelKey: ac.power === true ? 'rooms.ac.off' : 'state.on',
      status: input.status,
      command: key === null ? null : { kind: 'climate', key, power: ac.power !== true },
      ...unavailable,
      locale,
    }),
    warmer: control({
      id: `rooms.ac.warmer:${ac.unit}`,
      labelKey: 'unit.celsius',
      labelParams: { value: `+${SETPOINT_STEP_C}` },
      status: input.status,
      command:
        key === null || setpoint === null
          ? null
          : { kind: 'climate', key, setpointC: Math.min(SETPOINT_MAX_C, setpoint + SETPOINT_STEP_C) },
      ...(key === null
        ? unavailable
        : setpoint === null
          ? { unavailableKey: 'rooms.ac.setpoint.unknown' }
          : {}),
      locale,
    }),
    cooler: control({
      id: `rooms.ac.cooler:${ac.unit}`,
      labelKey: 'unit.celsius',
      labelParams: { value: `-${SETPOINT_STEP_C}` },
      status: input.status,
      command:
        key === null || setpoint === null
          ? null
          : { kind: 'climate', key, setpointC: Math.max(SETPOINT_MIN_C, setpoint - SETPOINT_STEP_C) },
      ...(key === null
        ? unavailable
        : setpoint === null
          ? { unavailableKey: 'rooms.ac.setpoint.unknown' }
          : {}),
      locale,
    }),
    drySuggestion: wantsDryMode(ac)
      ? {
          text: st('rooms.ac.dry.suggestion', undefined, options),
          control: control({
            id: `rooms.ac.dry:${ac.unit}`,
            labelKey: 'rooms.ac.dry.apply',
            status: input.status,
            command: key === null ? null : { kind: 'climate', key, mode: 'dry' },
            ...unavailable,
            locale,
          }),
        }
      : null,
    pendingText:
      ac.pending !== null && !ac.pending.resolved ? st('rooms.ac.pending', undefined, options) : null,
    // An IR command that was never confirmed is the silent failure
    // `ac_ir_command_lost` exists to prove happens. The customer is told, in
    // the same breath, that nothing is queued.
    unverifiedText:
      ac.pending !== null && ac.pending.resolved && !ac.pending.verified
        ? st('rooms.ac.unverified', undefined, options)
        : null,
  };
}

function suggestionCard(suggestion: SuggestionView, input: ScreenInput): SuggestionCardView {
  const locale = input.locale ?? getLocale();
  const options = { locale };
  const pattern = suggestion.pattern;
  return {
    id: suggestion.id,
    // The hub writes the title and the explanation; the app does not
    // paraphrase a proposal it is asking somebody to agree to.
    title: suggestion.title,
    explanation: suggestion.explanation,
    evidenceLabel:
      pattern === null
        ? st('shell.empty', undefined, options)
        : st(
            'rooms.suggestions.evidence',
            { days: pattern.daysSeen, window: Math.round(pattern.windowDays) },
            options,
          ),
    nothingHappensText: st('rooms.suggestions.nothingHappens', undefined, options),
    // Answering a suggestion is a decision recorded on the hub, not an entity
    // command -- there is no entity for "yes". It still goes through
    // `control()`, so it is disabled offline like everything else: a "yes"
    // that vanished into a dead link would leave the customer believing they
    // had agreed to something.
    accept: control({
      id: `rooms.suggestion.accept:${suggestion.id}`,
      labelKey: 'rooms.suggestions.accept',
      status: input.status,
      command: { kind: 'post', path: `/suggestions/${encodeURIComponent(suggestion.id)}/accept` },
      locale,
    }),
    dismiss: control({
      id: `rooms.suggestion.dismiss:${suggestion.id}`,
      labelKey: 'rooms.suggestions.dismiss',
      status: input.status,
      command: { kind: 'post', path: `/suggestions/${encodeURIComponent(suggestion.id)}/dismiss` },
      locale,
    }),
  };
}
