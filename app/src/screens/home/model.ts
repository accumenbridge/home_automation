/**
 * Home: what the house costs today, what needs a person, and what is on.
 *
 * The screen answers three questions in the order a person asks them on the way
 * through the door -- "is anything wrong", "what is this costing me", "turn
 * that off" -- and nothing else. Everything with a second sentence attached
 * lives one tab across.
 *
 * TODAY'S RUPEES ARE NOT COMPUTED HERE
 * -----------------------------------
 * Under a telescopic tariff the price of a unit depends on how many units the
 * *house* has used this cycle, so today's units multiplied by an average rate
 * is a number that looks right and is not. If the hub has not sent
 * `cost_today_inr`, this screen says nothing rather than doing that
 * multiplication -- and still shows the cycle-to-date charge, which the hub
 * does compute, so the card is never empty of money for no reason.
 */

import type { Alert } from '../../api/types';
import {
  amount,
  control,
  confirmation,
  connectionBanner,
  houseModeLabel,
  money,
  moneyOf,
  onOffLabel,
  presenceTone,
  roomStateLabel,
  type PresenceTone,
  type ScreenInput,
} from '../shell/present';
import { st } from '../../components/i18n';
import { getLocale } from '../../i18n';
import type {
  ControlView,
  RoomStateName,
  ShellCommand,
  SwitchView,
  ValueView,
} from '../shell/types';

/** How many switches the quick row holds before it stops being quick. */
export const QUICK_TOGGLE_LIMIT = 6;

export interface QuickToggleView {
  readonly key: string;
  readonly label: string;
  readonly room: string;
  readonly roomState: RoomStateName;
  readonly tone: PresenceTone;
  readonly on: boolean | null;
  readonly stateLabel: string;
  readonly control: ControlView;
}

export interface AttentionItemView {
  readonly id: string;
  readonly tier: Alert['tier'];
  readonly tierLabel: string;
  readonly message: string;
  /** Alerts about money carry rupees; the tier decides nothing about that. */
  readonly money: ValueView | null;
  readonly at: string | null;
  readonly room: string | null;
}

export interface HouseCardView {
  readonly modeLabel: string;
  readonly armed: boolean;
  readonly armedLabel: string;
  readonly bodiesLabel: string;
  readonly roomsLabel: string;
  readonly supplyLabel: string;
  readonly supplyIsInverter: boolean;
  readonly rooms: readonly { readonly room: string; readonly label: string; readonly tone: PresenceTone }[];
}

export interface HomeModel {
  readonly title: string;
  readonly banner: ReturnType<typeof connectionBanner>;
  readonly today: { readonly label: string; readonly value: ValueView | null; readonly emptyText: string };
  readonly cycle: {
    readonly label: string;
    readonly charge: ValueView;
    readonly units: ValueView;
    readonly disclosure: string | null;
  };
  readonly attention: {
    readonly title: string;
    readonly items: readonly AttentionItemView[];
    readonly emptyText: string;
  };
  readonly quick: {
    readonly title: string;
    readonly toggles: readonly QuickToggleView[];
    readonly emptyText: string;
  };
  readonly house: HouseCardView;
  readonly allOff: ControlView;
}

const TIER_KEYS = {
  safety: 'alert.tier.safety',
  financial: 'alert.tier.financial',
  informational: 'alert.tier.informational',
} as const;

/** Safety first, then money, then the rest; newest first inside a tier. */
const TIER_ORDER = { safety: 0, financial: 1, informational: 2 } as const;

export function buildHomeModel(input: ScreenInput): HomeModel {
  const locale = input.locale ?? getLocale();
  const { data, status } = input;
  const options = { locale };

  const attention = [...data.alerts]
    .sort((a, b) => TIER_ORDER[a.tier] - TIER_ORDER[b.tier] || (b.at ?? '').localeCompare(a.at ?? ''))
    .map((alert, index): AttentionItemView => ({
      id: `${alert.type}:${alert.at ?? index}`,
      tier: alert.tier,
      tierLabel: st(TIER_KEYS[alert.tier], undefined, options),
      // The hub writes this sentence, in rupees, having decided it is worth a
      // person's attention. The app does not rewrite it.
      message: alert.message,
      money:
        alert.rupees === null
          ? null
          : money(alert.rupees, alert.tier === 'financial' ? 'estimated' : 'measured', options),
      at: alert.at,
      room: alert.room,
    }));

  const bill = data.tariff.billSoFar;
  const disclosure =
    bill !== null && bill.omissions.length > 0
      ? st(
          'energy.omissions',
          { items: bill.omissions.map((item) => st(`energy.omission.${item}`, undefined, options)).join(', ') },
          options,
        )
      : null;

  return {
    title: st('home.title', undefined, options),
    banner: connectionBanner(status, options),
    today: {
      label: st('home.todayCost', undefined, options),
      value: data.tariff.costToday === null ? null : moneyOf(data.tariff.costToday, options),
      emptyText: st('home.todayCost.none', undefined, options),
    },
    cycle: {
      label: st('home.cycleCost', undefined, options),
      charge: money(bill === null ? null : bill.energyCharge, bill?.confidence ?? 'unknown', options),
      units: amount(data.tariff.unitsSoFar, 'measured', { ...options, decimals: 0 }),
      disclosure,
    },
    attention: {
      title: st('home.needsAttention', undefined, options),
      items: attention,
      emptyText: st('home.needsAttention.none', undefined, options),
    },
    quick: {
      title: st('home.quickToggles', undefined, options),
      toggles: quickToggles(input),
      emptyText: st('home.quickToggles.empty', undefined, options),
    },
    house: houseCard(input),
    allOff: allOffControl(input),
  };
}

/**
 * The switches worth a thumb on the front page.
 *
 * Occupied rooms first, then everything else, alphabetically inside each group
 * so the row does not reshuffle under a finger every time a radar twitches. A
 * switch whose state the hub cannot report is still offered -- it can still be
 * commanded, and hiding it would be pretending the house is smaller than it is.
 */
export function quickToggles(input: ScreenInput): QuickToggleView[] {
  const locale = input.locale ?? getLocale();
  const options = { locale };
  const rank: Readonly<Record<RoomStateName, number>> = {
    occupied: 0,
    transient: 1,
    grace: 2,
    empty: 3,
    unknown: 4,
  };
  const rows: { room: string; state: RoomStateName; entry: SwitchView }[] = [];
  for (const room of input.data.rooms) {
    for (const entry of room.switches) {
      if (entry.essential) {
        continue;
      }
      rows.push({ room: room.room, state: room.state, entry });
    }
  }
  rows.sort(
    (a, b) =>
      rank[a.state] - rank[b.state] ||
      a.room.localeCompare(b.room) ||
      a.entry.label.localeCompare(b.entry.label),
  );
  return rows.slice(0, QUICK_TOGGLE_LIMIT).map(({ room, state, entry }) => ({
    key: entry.key,
    label: entry.label,
    room,
    roomState: state,
    tone: presenceTone(state),
    on: entry.on,
    stateLabel: onOffLabel(entry.on, options),
    control: control({
      id: `home.toggle:${entry.key}`,
      labelKey: entry.on === true ? 'state.off' : 'state.on',
      status: input.status,
      // An unknown state is switched *on*: the customer pressing a tile they
      // cannot read is asking for the light, not for a toggle of something
      // they cannot see.
      command: entry.key === '' ? null : { kind: 'switch', key: entry.key, on: entry.on !== true },
      ...(entry.available ? {} : { unavailableKey: 'error.device-offline' }),
      locale,
    }),
  }));
}

function houseCard(input: ScreenInput): HouseCardView {
  const locale = input.locale ?? getLocale();
  const options = { locale };
  const { house, energy } = input.data;
  const bodies = house.bodies;
  const bodiesLabel =
    bodies === null
      ? st('state.unknown', undefined, options)
      : bodies <= 0
        ? st('home.bodies.none', undefined, options)
        : bodies === 1
          ? st('home.bodies.one', undefined, options)
          : st('home.bodies.many', { count: bodies }, options);
  const roomNames = Object.keys(house.rooms).sort();
  const inUse = roomNames.filter(
    (room) => house.rooms[room] === 'occupied' || house.rooms[room] === 'transient',
  ).length;
  const supplyKey =
    energy.mode === 'grid'
      ? 'home.supply.grid'
      : energy.mode === 'inverter'
        ? 'home.supply.inverter'
        : 'home.supply.unknown';
  return {
    modeLabel: houseModeLabel(house.mode, options),
    armed: house.armed,
    armedLabel: st(house.armed ? 'home.armed' : 'home.disarmed', undefined, options),
    bodiesLabel,
    roomsLabel: st('home.roomsInUse', { count: inUse, total: roomNames.length }, options),
    supplyLabel: st(supplyKey, undefined, options),
    supplyIsInverter: energy.mode === 'inverter',
    rooms: roomNames.map((room) => {
      const state = house.rooms[room] ?? 'unknown';
      return { room, label: roomStateLabel(state, options), tone: presenceTone(state) };
    }),
  };
}

/**
 * "Switch everything off", as one batch.
 *
 * Essential loads are not in it. A fridge, a pump and a pooja lamp are marked
 * essential in the house file precisely so that a sleepy thumb on the way to
 * bed cannot defrost the freezer.
 */
export function allOffCommands(input: ScreenInput): ShellCommand[] {
  const commands: ShellCommand[] = [];
  for (const room of input.data.rooms) {
    for (const entry of room.switches) {
      if (entry.essential || entry.key === '' || entry.on === false) {
        continue;
      }
      commands.push({ kind: 'switch', key: entry.key, on: false });
    }
  }
  return commands;
}

function allOffControl(input: ScreenInput): ControlView {
  const locale = input.locale ?? getLocale();
  const commands = allOffCommands(input);
  return control({
    id: 'home.allOff',
    labelKey: 'home.allOff',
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
  });
}
