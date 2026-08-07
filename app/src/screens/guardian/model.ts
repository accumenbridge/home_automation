/**
 * Guardian: what the house did for itself while nobody was in it.
 *
 * The reader of this screen is four thousand kilometres away and the house is
 * locked. They cannot check anything, so every claim on it has to carry its own
 * evidence:
 *
 * * A **caretaker visit** is a fob tap bracketed by another fob tap. A tap says
 *   *who*; a presence node says there was a who at all. Where the two agree the
 *   owner gets a fact, and where they disagree -- a tap and nothing seen -- the
 *   disagreement is the interesting event, so it is shown rather than smoothed
 *   over. Photos are shown with the time they were taken, and a photo with no
 *   timestamp is shown without one: fabricating a time on evidence about who
 *   was inside somebody's house is not a rounding error.
 * * A **leak** shows whether the main valve was shut, because "we saw water" and
 *   "we saw water and stopped it" are different messages.
 * * The **main valve** sits behind a confirmation with the consequence spelled
 *   out. Shutting it stops every tap in the house and nobody inside can undo it
 *   from a wall; opening it while the leak is still there starts the water
 *   again. Neither is a thing to do by brushing a screen in a pocket.
 * * **Occupancy simulation** shows what it has learned and what it will do
 *   next. A house that pretends to be lived in without telling its owner when
 *   is a house whose owner cannot tell simulation from an intruder.
 */

import { getLocale } from '../../i18n';
import { formatSeconds, st } from '../../components/i18n';
import {
  clockTime,
  confirmation,
  connectionBanner,
  control,
  houseModeLabel,
  quantity,
  type ScreenInput,
} from '../shell/present';
import type { ControlView, LeakView, ValueView, VisitView } from '../shell/types';

export interface HumidityRowView {
  readonly room: string;
  readonly label: string;
  readonly value: ValueView;
}

export interface DryCycleRowView {
  readonly room: string;
  readonly running: boolean;
  readonly whenLabel: string;
  readonly changeLabel: string;
  readonly why: string;
}

export interface PhotoRowView {
  readonly ref: string;
  /** The time it was taken, or "Unknown". Never the time it was fetched. */
  readonly takenLabel: string;
  readonly hasTimestamp: boolean;
}

export interface VisitRowView {
  readonly who: string;
  readonly whenLabel: string;
  readonly durationLabel: string;
  readonly corroborationLabel: string;
  readonly corroborated: boolean;
  readonly photosLabel: string;
  readonly photos: readonly PhotoRowView[];
}

export interface LeakRowView {
  readonly sensor: string;
  readonly entryLabel: string;
  readonly mainLabel: string;
  readonly mainShut: boolean;
}

export interface SimulationRowView {
  readonly target: string;
  readonly stateLabel: string;
  readonly planLabel: string;
  readonly learnedLabel: string;
}

export interface GuardianModel {
  readonly title: string;
  readonly banner: ReturnType<typeof connectionBanner>;
  readonly vacancy: {
    readonly headline: string;
    readonly modeLabel: string;
    readonly watchingText: string;
    readonly active: boolean;
  };
  readonly humidity: {
    readonly title: string;
    readonly rows: readonly HumidityRowView[];
    readonly emptyText: string;
  };
  readonly dry: {
    readonly title: string;
    readonly rows: readonly DryCycleRowView[];
    readonly emptyText: string;
  };
  readonly visits: {
    readonly title: string;
    readonly rows: readonly VisitRowView[];
    readonly emptyText: string;
  };
  readonly leaks: {
    readonly title: string;
    readonly rows: readonly LeakRowView[];
    readonly dryText: string;
    readonly valveStateLabel: string;
    readonly valve: ControlView;
  };
  readonly simulation: {
    readonly title: string;
    readonly rows: readonly SimulationRowView[];
    readonly emptyText: string;
  };
}

export function buildGuardianModel(input: ScreenInput): GuardianModel {
  const locale = input.locale ?? getLocale();
  const options = { locale };
  const guardian = input.data.guardian;
  const vacant = guardian.mode === 'vacant' || guardian.mode === 'away';

  const visits = [...guardian.visits];
  if (guardian.openVisit !== null) {
    visits.push(guardian.openVisit);
  }

  return {
    title: st('guardian.title', undefined, options),
    banner: connectionBanner(input.status, options),
    vacancy: {
      headline: st(vacant ? 'guardian.vacant' : 'guardian.occupied', undefined, options),
      modeLabel: houseModeLabel(guardian.mode, options),
      watchingText: st(
        guardian.active ? 'guardian.watching' : 'guardian.notWatching',
        undefined,
        options,
      ),
      active: guardian.active,
    },
    humidity: {
      title: st('guardian.humidity.title', undefined, options),
      rows: guardian.humidity.map((row): HumidityRowView => {
        const value = quantity('unit.percent', row.humidity, options);
        return {
          room: row.room,
          label: st('guardian.humidity.room', { room: row.room, value: value.text }, options),
          value,
        };
      }),
      emptyText: st('guardian.humidity.empty', undefined, options),
    },
    dry: {
      title: st('guardian.dry.title', undefined, options),
      rows: guardian.dryCycles
        .slice()
        .reverse()
        .map((cycle): DryCycleRowView => ({
          room: cycle.room,
          running: cycle.running,
          whenLabel: cycle.running
            ? st('guardian.dry.running', { room: cycle.room }, options)
            : st(
                'guardian.dry.entry',
                {
                  room: cycle.room,
                  start: clockTime(cycle.startedAt, options),
                  end: clockTime(cycle.endedAt, options),
                },
                options,
              ),
          changeLabel: st(
            'guardian.dry.change',
            {
              start: quantity(
                'unit.percent',
                { value: cycle.startRh, confidence: cycle.startRh === null ? 'unknown' : 'measured', unit: '%' },
                options,
              ).text,
              end: quantity(
                'unit.percent',
                { value: cycle.endRh, confidence: cycle.endRh === null ? 'unknown' : 'measured', unit: '%' },
                options,
              ).text,
            },
            options,
          ),
          why: cycle.why,
        })),
      emptyText: st('guardian.dry.empty', undefined, options),
    },
    visits: {
      title: st('guardian.visits.title', undefined, options),
      rows: visits.map((visit) => visitRow(visit, input)),
      emptyText: st('guardian.visits.empty', undefined, options),
    },
    leaks: {
      title: st('guardian.leaks.title', undefined, options),
      rows: guardian.leaks
        .slice()
        .reverse()
        .map((leak) => leakRow(leak, input)),
      dryText: st('guardian.leaks.dry', undefined, options),
      valveStateLabel: st(
        guardian.mainShut ? 'guardian.valve.shut' : 'guardian.valve.open',
        undefined,
        options,
      ),
      valve: valveControl(input),
    },
    simulation: {
      title: st('guardian.simulation.title', undefined, options),
      rows: guardian.simulated.map((channel): SimulationRowView => {
        const next = channel.plan[0];
        return {
          target: channel.target,
          stateLabel: st(
            channel.on === true ? 'guardian.simulation.on' : 'guardian.simulation.off',
            { target: channel.target },
            options,
          ),
          planLabel:
            next === undefined
              ? st('guardian.simulation.noPlan', undefined, options)
              : st(
                  'guardian.simulation.plan',
                  { start: clockTime(next.opens, options), end: clockTime(next.closes, options) },
                  options,
                ),
          learnedLabel: st('guardian.simulation.learned', { slots: channel.slots }, options),
        };
      }),
      emptyText: st('guardian.simulation.empty', undefined, options),
    },
  };
}

function visitRow(visit: VisitView, input: ScreenInput): VisitRowView {
  const locale = input.locale ?? getLocale();
  const options = { locale };
  const open = visit.endedAt === null;
  return {
    who: visit.who,
    whenLabel: open
      ? st('guardian.visit.open', { who: visit.who, start: clockTime(visit.startedAt, options) }, options)
      : st(
          'guardian.visit.closed',
          {
            who: visit.who,
            start: clockTime(visit.startedAt, options),
            end: clockTime(visit.endedAt, options),
          },
          options,
        ),
    durationLabel: st(
      'guardian.visit.duration',
      { duration: formatSeconds(visit.durationS, locale) },
      options,
    ),
    corroborationLabel: st(
      visit.corroborated ? 'guardian.visit.corroborated' : 'guardian.visit.uncorroborated',
      undefined,
      options,
    ),
    corroborated: visit.corroborated,
    photosLabel:
      visit.photos.length === 0
        ? st('guardian.visit.noPhotos', undefined, options)
        : st('guardian.visit.photos', { count: visit.photos.length }, options),
    photos: visit.photos.map((photo) => ({
      ref: photo.ref,
      takenLabel: st('guardian.visit.photo', { time: clockTime(photo.at, options) }, options),
      hasTimestamp: photo.at !== null,
    })),
  };
}

function leakRow(leak: LeakView, input: ScreenInput): LeakRowView {
  const locale = input.locale ?? getLocale();
  const options = { locale };
  return {
    sensor: leak.sensor,
    entryLabel:
      leak.room === null
        ? st(
            'guardian.leak.entry.noRoom',
            { sensor: leak.sensor, time: clockTime(leak.at, options) },
            options,
          )
        : st(
            'guardian.leak.entry',
            { sensor: leak.sensor, room: leak.room, time: clockTime(leak.at, options) },
            options,
          ),
    mainLabel: st(
      leak.mainShut ? 'guardian.leak.mainShut' : 'guardian.leak.mainOpen',
      undefined,
      options,
    ),
    mainShut: leak.mainShut,
  };
}

/**
 * The main valve, behind a confirmation.
 *
 * When the hub has not named the valve entity the control is disabled with that
 * as its stated reason. There is no fallback key and no guess: commanding the
 * wrong entity here means switching something else in somebody's house.
 */
export function valveControl(input: ScreenInput): ControlView {
  const locale = input.locale ?? getLocale();
  const guardian = input.data.guardian;
  const key = guardian.mainValveEntity;
  const shutting = !guardian.mainShut;
  // `valveOpenState` is the entity value that means open, because some valves
  // are wired active-low and a hardcoded `true` would shut one by opening it.
  const target = shutting ? !guardian.valveOpenState : guardian.valveOpenState;
  return control({
    id: 'guardian.valve',
    labelKey: shutting ? 'guardian.valve.shutAction' : 'guardian.valve.openAction',
    status: input.status,
    command: key === null ? null : { kind: 'switch', key, on: target },
    ...(key === null ? { unavailableKey: 'guardian.valve.unavailable' } : {}),
    confirm: confirmation(
      shutting ? 'guardian.valve.confirm.shut.title' : 'guardian.valve.confirm.open.title',
      shutting ? 'guardian.valve.confirm.shut.body' : 'guardian.valve.confirm.open.body',
      shutting ? 'guardian.valve.shutAction' : 'guardian.valve.openAction',
      { locale },
    ),
    locale,
  });
}
