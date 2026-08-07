/**
 * The consumer shell.
 *
 * WHAT IS AND IS NOT EXERCISED HERE
 * ---------------------------------
 * Everything that decides something: the readers that turn the hub's JSON into
 * the app's shapes, the five screen models that turn those into text and
 * controls, the dispatcher that turns a control into a call on the client, and
 * the two catalogues. All of it is plain TypeScript with no `react-native`
 * import anywhere in it, which is exactly why `npx jest` needs no emulator, no
 * Metro bundler and no device -- the same trade `src/connection` makes.
 *
 * The `.tsx` files are rendering only, and they are checked two ways: `tsc`
 * typechecks every prop against the model types (`npm run typecheck`), and the
 * source scan at the bottom of this file fails the build if any of them -- or
 * any model, or the tab bar -- contains a user-visible string that did not come
 * out of a catalogue. That scan is the test that matters most in here: a
 * hardcoded English sentence is invisible to a typechecker, invisible in
 * review, and perfectly visible to the Malayalam-speaking parent this product
 * is for.
 *
 * The fixture is not invented. The tariff figures in it come from
 * `hub/veyviz_agent/tariff.py` run against a bi-monthly household -- ₹2,865 of
 * energy charge at 500 units, ₹3,381.75 at 501, a ₹516.75 cliff -- and the
 * bi-monthly cycle is deliberate: its first boundary is 500, not 250, so a
 * screen that had 250 baked into it anywhere fails these tests.
 */

import * as fs from 'fs';
import * as path from 'path';

import type { Alert } from '../src/api/types';
import type { VeyvizClient } from '../src/api/client';
import type { CommandResult } from '../src/connection/commandGate';
import { ControlUnavailableError } from '../src/connection/errors';
import type { ConnectionStatus } from '../src/connection/types';
import { getLocale, setLocale, type Locale } from '../src/i18n';
import { SHELL_KEYS, formatMinutes, hasShellKey, shellEn, shellMl, st } from '../src/components/i18n';
import { crossingFromAlerts, emptyShellData, parseShellData, readMeasured } from '../src/screens/shell/parse';
import { control, money, offlineStatus, quantity } from '../src/screens/shell/present';
import { dispatch, dispatchBatch, dispatchControl } from '../src/screens/shell/dispatch';
import { RestShellDataSource, SHELL_PATH, StaticShellDataSource } from '../src/screens/shell/source';
import type { ControlView, ShellCommand, ShellData } from '../src/screens/shell/types';
import { buildHomeModel, allOffCommands, quickToggles } from '../src/screens/home/model';
import { buildEnergyModel, buildGauge, crossingBlock, omissionsFor } from '../src/screens/energy/model';
import { buildRoomsModel, holdRemainingSeconds, wantsDryMode } from '../src/screens/rooms/model';
import { DISMISS_REASONS, buildHealthModel, thresholdControl } from '../src/screens/health/model';
import { buildGuardianModel, valveControl } from '../src/screens/guardian/model';
import { TABS, badgeCount, tabLabel } from '../src/navigation/tabs';

// --------------------------------------------------------------------- fixture

const NOW = Date.parse('2026-08-07T18:20:00+05:30');

const BILL_SO_FAR = {
  units: 402,
  cycle: 'bi_monthly',
  telescopic: true,
  band_rate_inr_per_unit: null,
  energy_charge_inr: 2032.0,
  duty_inr: 203.2,
  meter_rent_inr: 12.0,
  fixed_charge_inr: null,
  fuel_surcharge_inr: null,
  total_inr: 2247.2,
  effective_rate_inr_per_unit: 5.0547,
  complete: false,
  omissions: ['fixed charge', 'fuel surcharge'],
  confidence: 'estimated',
  order_ref: 'KSERC OP No. 18/2023, order dated 05.12.2024 (second-step rates)',
  verified_against_gazette: false,
};

const PROJECTED_BILL = {
  ...BILL_SO_FAR,
  units: 553,
  telescopic: false,
  band_rate_inr_per_unit: 6.75,
  energy_charge_inr: 3732.75,
  duty_inr: 373.28,
  total_inr: 4118.03,
  effective_rate_inr_per_unit: 6.75,
};

/** The `slab_warning` the hub raised, with the crossing figures in its detail. */
const SLAB_ALERT: Alert = {
  type: 'slab_warning',
  tier: 'financial',
  message:
    'On course for about 553 units this cycle, past 500. The unit after 500 costs Rs 516.75.',
  at: '2026-08-07T10:00:00+05:30',
  site: 'veyviz-demo',
  room: null,
  rupees: 516.75,
  detail: {
    boundary_units: 500,
    energy_charge_at_boundary_inr: 2865.0,
    energy_charge_one_unit_over_inr: 3381.75,
    crossing_cost_inr: 516.75,
    band_rate_inr_per_unit: 6.75,
  },
};

const LEAK_ALERT: Alert = {
  type: 'leak',
  tier: 'safety',
  message: 'Water at the utility room sensor. The main valve was shut.',
  at: '2026-08-07T17:55:00+05:30',
  site: 'veyviz-demo',
  room: 'utility',
  rupees: null,
  detail: {},
};

function hubDocument(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    at: '2026-08-07T18:20:00+05:30',
    site: 'veyviz-demo',
    house: {
      mode: 'home_awake',
      mode_since: '2026-08-07T06:10:00+05:30',
      armed: false,
      bodies: 3,
      rooms: { living: 'occupied', bed1: 'empty', bed2: 'transient', kitchen: 'grace' },
    },
    tariff: {
      units_so_far: 402.4,
      projected_units: 553.2,
      projection_low_units: 512.0,
      projection_high_units: 594.4,
      elapsed_days: 41.2,
      cycle_days: 61.0,
      daily_rate_units: 9.8,
      confidence: 'estimated',
      cycle: 'bi_monthly',
      boundaries: [500, 600, 700, 800, 1000],
      next_boundary_units: 500,
      warned_boundaries: [500],
      bill_so_far: BILL_SO_FAR,
      projected_bill: PROJECTED_BILL,
      units_today: 9.1,
      cost_today_inr: { value: 61.4, confidence: 'estimated', unit: 'INR' },
      history: [
        {
          cycle_start: '2026-04-06T00:00:00+05:30',
          cycle_end: '2026-06-06T00:00:00+05:30',
          units: 388.2,
          bill: { ...BILL_SO_FAR, units: 388, energy_charge_inr: 1931.2 },
        },
      ],
    },
    energy: {
      mode: 'grid',
      mode_reason: 'the mains-side sense reads 232 V',
      estimated: false,
      confidence: 'measured',
      assumed_voltage_v: null,
      grid_voltage_v: 232.4,
      unmetered_s: 0.0,
      overloaded: false,
      readings: {
        house_power: { value: 1840.0, confidence: 'measured', unit: 'W' },
        'circuit.kitchen.power': { value: 620.0, confidence: 'measured', unit: 'W' },
      },
      cost: {
        units: 402.4,
        energy_charge_inr: 2032.0,
        circuits: {
          kitchen: { kwh: 141.2, share: 0.351, rupees: 713.2 },
          bed1: { kwh: 96.4, share: 0.2396, rupees: 486.9 },
          living: { kwh: 164.8, share: 0.4094, rupees: 831.9 },
        },
        confidence: 'estimated',
        disclosure: 'energy charge and duty only -- fixed charge is not included',
      },
    },
    rooms: [
      {
        room: 'living',
        state: 'occupied',
        temperature_c: { value: 28.4, confidence: 'measured', unit: '°C' },
        humidity_pct: { value: 78.0, confidence: 'measured', unit: '%' },
        switches: [
          { key: 'sw_living.relay1', label: 'Ceiling light', kind: 'light', on: true, available: true },
          { key: 'sw_living.relay2', label: 'Fan', kind: 'fan', on: false, available: true },
          {
            key: 'sw_living.relay3',
            label: 'Pooja lamp',
            kind: 'lamp',
            on: true,
            available: true,
            essential: true,
          },
        ],
        holds: [
          {
            key: 'sw_living.hold2',
            target: 'sw_living.relay2',
            label: 'Fan',
            active: true,
            until: '2026-08-07T19:20:00+05:30',
          },
        ],
        ac: {
          unit: 'living_ac',
          room: 'living',
          key: 'ir_living.climate',
          transport: 'ir',
          power_w: { value: 980.0, confidence: 'measured', unit: 'W' },
          indoor_c: { value: 27.2, confidence: 'measured', unit: '°C' },
          heat_index: { value: 32.6, confidence: 'estimated', unit: '°C' },
          humidity: { value: 78.0, confidence: 'measured', unit: '%' },
          preferred_setpoint_c: { value: 25.0, confidence: 'estimated', unit: '°C' },
          command: { power: true, mode: 'cool', setpoint_c: 22.0, fan: 'auto' },
          pending: { sent_at: '2026-08-07T18:19:00+05:30', attempts: 2, resolved: true, verified: false },
        },
      },
      {
        room: 'bed1',
        state: 'empty',
        switches: [
          { key: 'sw_bed1.relay1', label: 'Light', kind: 'light', on: null, available: false },
        ],
        holds: [
          {
            key: 'sw_bed1.hold1',
            target: 'sw_bed1.relay1',
            label: 'Light',
            active: true,
            until: null,
          },
        ],
      },
    ],
    suggestions: {
      window_days: 14,
      suggestions: [
        {
          id: 'geyser_morning_window',
          at: '2026-08-06T05:40:00+05:30',
          evidence: 'strong',
          title: 'Heat the water at 05:35 on weekdays?',
          explanation: 'The geyser has been switched on within ten minutes of 05:35 on nine days.',
          confidence: 0.82,
          rule: 'geyser_window',
          pattern: {
            load: 'geyser',
            kind: 'geyser',
            room: 'bath1',
            days_seen: 9,
            window_days: 14,
            observations: 11,
            confidence: 0.82,
          },
        },
      ],
    },
    health: {
      at: '2026-08-07T18:00:00+05:30',
      threshold_pct: 20.0,
      baseline_window_days: 28,
      recent_window_days: 7,
      confidence: 'estimated',
      disclosure:
        'Appliance figures are estimates: they are means over a window of measured cycles.',
      appliances: {
        fridge: {
          name: 'fridge',
          label: 'Kitchen fridge',
          room: 'kitchen',
          cycles_held: 214,
          cycles_dropped: 3,
          ambient_c: 29.4,
          temperature_sensitive: true,
          judgement: {
            appliance: 'fridge',
            judged: true,
            reason: '',
            deviations: [
              {
                metric: 'duty_cycle',
                judged: true,
                flagged: true,
                observed: 0.42,
                expected: 0.34,
                deviation_pct: 23.5,
                unit: null,
                normalised_for_temperature: true,
                ambient_c: 29.4,
                samples: 41,
                shape: 'trend',
                confidence: 'estimated',
                reason: 'duty cycle 23.5 % above the fitted baseline at this temperature',
              },
            ],
          },
        },
        pump: {
          name: 'pump',
          label: 'Borewell pump',
          room: 'utility',
          cycles_held: 6,
          cycles_dropped: 0,
          ambient_c: null,
          temperature_sensitive: false,
          judgement: {
            appliance: 'pump',
            judged: false,
            reason: 'only 6 cycles held; 20 are needed for a baseline',
            deviations: [],
          },
        },
      },
      dismissed: {},
    },
    guardian: {
      mode: 'vacant',
      active: true,
      main_shut: true,
      main_valve_entity: 'util.valve_main',
      valve_open_state: true,
      drying: ['bed2'],
      dry_cycles: [
        {
          room: 'bed2',
          unit: 'bed2_ac',
          started_at: '2026-08-07T14:00:00+05:30',
          ended_at: null,
          start_rh: 79.0,
          end_rh: null,
          duration_s: null,
          why: 'humidity above 75 % for two hours',
        },
        {
          room: 'living',
          unit: 'living_ac',
          started_at: '2026-08-05T13:00:00+05:30',
          ended_at: '2026-08-05T14:10:00+05:30',
          start_rh: 78.0,
          end_rh: 62.0,
          duration_s: 4200,
          why: 'humidity above 75 % for two hours',
        },
      ],
      leaks: [
        {
          at: '2026-08-07T17:55:00+05:30',
          sensor: 'utility_leak',
          room: 'utility',
          main_shut: true,
        },
      ],
      visits: [
        {
          who: 'caretaker_ravi',
          started_at: '2026-08-06T09:15:00+05:30',
          ended_at: '2026-08-06T10:00:00+05:30',
          duration_s: 2700,
          bodies_seen: 1,
          corroborated: true,
          photos: [
            { ref: 'visit-1-front.jpg', at: '2026-08-06T09:16:00+05:30' },
            'visit-1-untimed.jpg',
          ],
          closed_by: 'tag',
        },
      ],
      open_visit: null,
      humidity: {
        bed2: { value: 79.0, confidence: 'measured', unit: '%' },
        living: { value: 71.0, confidence: 'measured', unit: '%' },
      },
      simulated: {
        'sw_living.relay1': {
          on: true,
          slots: 14,
          plan: [['2026-08-07T19:10:00+05:30', '2026-08-07T22:05:00+05:30']],
        },
      },
    },
    ...overrides,
  };
}

const ALERTS: Alert[] = [SLAB_ALERT, LEAK_ALERT];

function fixture(overrides: Record<string, unknown> = {}): ShellData {
  return parseShellData(hubDocument(overrides), ALERTS);
}

function statusFor(state: 'local' | 'remote' | 'offline'): ConnectionStatus {
  if (state === 'offline') {
    return { ...offlineStatus(NOW), reason: 'link-lost' };
  }
  return {
    state,
    since: NOW,
    endpoint: {
      path: state === 'local' ? 'local' : 'remote',
      authority: 'veyviz.local:8123',
      httpUrl: 'http://veyviz.local:8123/api/v1',
      wsUrl: 'ws://veyviz.local:8123/api/v1/ws',
      site: 'veyviz-demo',
    },
    latencyMs: state === 'local' ? 18 : 240,
    withinLocalBudget: state === 'local',
    canControl: true,
    reason: state === 'local' ? 'local-hub-found' : 'remote-connected',
    lastError: null,
    attempt: 0,
    retryAt: null,
  };
}

const LOCAL = statusFor('local');
const OFFLINE = statusFor('offline');

/**
 * `HH:MM` for an instant, computed independently of the app.
 *
 * The fixture's timestamps carry `+05:30` and the CI box does not run in IST,
 * so an assertion written as a literal would pass in Kerala and fail in a
 * container -- which is precisely the class of test `docs/architecture.md`
 * rule 1 bans from the simulator, for the same reason.
 */
function hhmm(iso: string): string {
  return new Intl.DateTimeFormat('en-IN', {
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  }).format(new Date(iso));
}

function inputs(status: ConnectionStatus = LOCAL, locale: Locale = 'en', data = fixture()) {
  return { data, status, locale, now: NOW };
}

/** Every `ControlView` anywhere in a model, however deeply nested. */
function collectControls(value: unknown, found: ControlView[] = []): ControlView[] {
  if (value === null || typeof value !== 'object') {
    return found;
  }
  if (Array.isArray(value)) {
    for (const item of value) {
      collectControls(item, found);
    }
    return found;
  }
  const record = value as Record<string, unknown>;
  if (
    typeof record['id'] === 'string' &&
    typeof record['enabled'] === 'boolean' &&
    'disabledReason' in record &&
    'command' in record
  ) {
    found.push(record as unknown as ControlView);
    return found;
  }
  for (const item of Object.values(record)) {
    collectControls(item, found);
  }
  return found;
}

/** Every string anywhere in a model. */
function collectStrings(value: unknown, found: string[] = []): string[] {
  if (typeof value === 'string') {
    found.push(value);
    return found;
  }
  if (value === null || typeof value !== 'object') {
    return found;
  }
  for (const item of Object.values(value as Record<string, unknown>)) {
    collectStrings(item, found);
  }
  return found;
}

const MODEL_BUILDERS = [
  buildHomeModel,
  buildEnergyModel,
  buildRoomsModel,
  buildHealthModel,
  buildGuardianModel,
] as const;

afterEach(() => {
  setLocale('en');
});

// ----------------------------------------------------------------- the readers

describe('reading the hub', () => {
  test('a missing number is unknown, never zero', () => {
    expect(readMeasured(null)).toEqual({ value: null, confidence: 'unknown', unit: null });
    expect(readMeasured({ value: null, confidence: 'measured' })).toEqual({
      value: null,
      confidence: 'unknown',
      unit: null,
    });
    expect(readMeasured(Number.NaN).value).toBeNull();
    expect(readMeasured({ value: 0, confidence: 'measured', unit: 'W' })).toEqual({
      value: 0,
      confidence: 'measured',
      unit: 'W',
    });
  });

  test('a confidence this app does not recognise is treated as an estimate', () => {
    // Under-claiming is the only safe direction to be wrong in.
    expect(readMeasured({ value: 12, confidence: 'brand_new_level' }).confidence).toBe('estimated');
    expect(readMeasured({ value: 12, confidence: 'measured' }).confidence).toBe('measured');
  });

  test('a bill missing a component is an estimate whatever it claims', () => {
    const data = fixture();
    expect(data.tariff.billSoFar?.omissions).toEqual(['fixed charge', 'fuel surcharge']);
    expect(data.tariff.billSoFar?.complete).toBe(false);
    expect(data.tariff.billSoFar?.confidence).toBe('estimated');
    expect(data.tariff.billSoFar?.fixedCharge).toBeNull();
  });

  test('an unusable projection is dropped, not shown with a caveat', () => {
    const data = fixture({
      tariff: {
        units_so_far: 41.0,
        projected_units: 610.0,
        projection_low_units: 0.0,
        projection_high_units: 0.0,
        confidence: 'unknown',
        cycle: 'bi_monthly',
        elapsed_days: 4.0,
        cycle_days: 61.0,
        boundaries: [500, 600],
        next_boundary_units: 500,
        warned_boundaries: [],
        bill_so_far: BILL_SO_FAR,
        projection_withheld_because: 'only 4.0 of 61 days elapsed (7% of the cycle)',
      },
    });
    expect(data.tariff.projectedUnits).toBeNull();
    expect(data.tariff.projectedBill).toBeNull();
    expect(data.tariff.withheldBecause).toContain('7%');
  });

  test('the crossing figures come from the slab warning when the snapshot has none', () => {
    const data = fixture();
    expect(data.tariff.crossing).toEqual({
      boundaryUnits: 500,
      chargeAtBoundary: 2865.0,
      chargeOneOver: 3381.75,
      cost: 516.75,
      bandRate: 6.75,
    });
    expect(crossingFromAlerts([LEAK_ALERT])).toBeNull();
  });

  test('an empty document parses rather than throwing', () => {
    const empty = emptyShellData();
    expect(empty.rooms).toEqual([]);
    expect(empty.tariff.billSoFar).toBeNull();
    expect(empty.guardian.mainValveEntity).toBeNull();
    expect(parseShellData(undefined).alerts).toEqual([]);
    expect(parseShellData({ rooms: 'not a list', health: 7 }).health.appliances).toEqual([]);
  });

  test('a photo with no timestamp does not acquire one', () => {
    const photos = fixture().guardian.visits[0]?.photos ?? [];
    expect(photos).toHaveLength(2);
    expect(photos[0]?.at).toBe('2026-08-06T09:16:00+05:30');
    expect(photos[1]?.at).toBeNull();
  });
});

// ------------------------------------------------------------ estimate marking

describe('an estimate is never rendered as a fact', () => {
  test('estimated rupees carry the qualifier in the same string', () => {
    const estimated = money(516.75, 'estimated');
    expect(estimated.text).toBe('₹517 (estimated)');
    expect(estimated.estimated).toBe(true);
    expect(estimated.note).not.toBeNull();

    const measured = money(516.75, 'measured');
    expect(measured.text).toBe('₹517');
    expect(measured.estimated).toBe(false);
  });

  test('an unmeasurable figure is Unknown, never zero and never estimated', () => {
    expect(money(null).text).toBe('Unknown');
    expect(money(null).confidence).toBe('unknown');
    expect(quantity('unit.watts', { value: null, confidence: 'measured', unit: 'W' }).text).toBe(
      'Unknown',
    );
  });

  test('every estimated figure on every screen says so', () => {
    // The rule the whole `Confidence` type exists for, checked over the five
    // models at once rather than tile by tile.
    for (const build of MODEL_BUILDERS) {
      const model = build(inputs());
      const values = collectValueViews(model);
      expect(values.length).toBeGreaterThan(0);
      for (const value of values) {
        if (value.confidence === 'estimated') {
          expect(value.text).toContain(st('value.estimated.suffix', { value: '' }).trim());
          expect(value.estimated).toBe(true);
        }
      }
    }
  });

  test("today's cost is labelled because the reading behind it is", () => {
    const model = buildHomeModel(inputs());
    expect(model.today.value?.estimated).toBe(true);
    expect(model.today.value?.text).toContain('estimated');
  });

  test('the projected bill and the crossing cost are both estimates', () => {
    const model = buildEnergyModel(inputs());
    expect(model.projectionLines.some((line) => line.includes('estimated'))).toBe(true);
    expect(model.crossing?.cost.estimated).toBe(true);
  });

  test('appliance figures are estimates, and the observed value carries it', () => {
    const model = buildHealthModel(inputs());
    const fridge = model.appliances.find((appliance) => appliance.name === 'fridge');
    expect(fridge?.deviations[0]?.observed.estimated).toBe(true);
    expect(fridge?.deviations[0]?.expected.estimated).toBe(true);
  });
});

function collectValueViews(value: unknown, found: { text: string; confidence: string; estimated: boolean }[] = []) {
  if (value === null || typeof value !== 'object') {
    return found;
  }
  if (Array.isArray(value)) {
    for (const item of value) collectValueViews(item, found);
    return found;
  }
  const record = value as Record<string, unknown>;
  if (typeof record['text'] === 'string' && typeof record['estimated'] === 'boolean') {
    found.push(record as unknown as { text: string; confidence: string; estimated: boolean });
    return found;
  }
  for (const item of Object.values(record)) collectValueViews(item, found);
  return found;
}

// ------------------------------------------------------------------- the gauge

describe('the slab gauge', () => {
  test('the boundaries come from the hub, and 250 is nowhere in them', () => {
    const gauge = buildGauge(inputs());
    expect(gauge.ticks.map((tick) => tick.units)).toEqual([500, 600]);
    expect(gauge.ticks.some((tick) => tick.units === 250)).toBe(false);
    expect(gauge.ticks.find((tick) => tick.isNext)?.units).toBe(500);
  });

  test('a bi-monthly household is measured against 500, not 250', () => {
    const model = buildEnergyModel(inputs());
    expect(model.boundaryLine).toContain('500');
    expect(model.boundaryLine).not.toContain('250');
    expect(model.cycleLabel).toBe(shellEn['energy.cycle.biMonthly']);
  });

  test('the markers sit where the numbers are', () => {
    const gauge = buildGauge(inputs());
    expect(gauge.nowPosition).toBeGreaterThan(0);
    expect(gauge.nowPosition).toBeLessThan(1);
    expect(gauge.projection).not.toBeNull();
    expect(gauge.projection!.lowPosition).toBeLessThan(gauge.projection!.position);
    expect(gauge.projection!.position).toBeLessThan(gauge.projection!.highPosition);
    // The scale always leaves room past the furthest thing on it.
    expect(gauge.scaleMax).toBeGreaterThan(594.4);
  });

  test('the projection is a band, and it disappears when the hub withholds it', () => {
    const early = fixture({
      tariff: {
        units_so_far: 41.0,
        confidence: 'unknown',
        cycle: 'bi_monthly',
        elapsed_days: 4.0,
        cycle_days: 61.0,
        boundaries: [500, 600],
        next_boundary_units: 500,
        warned_boundaries: [],
        bill_so_far: BILL_SO_FAR,
        projection_withheld_because: 'only 4.0 of 61 days elapsed',
      },
    });
    const model = buildEnergyModel(inputs(LOCAL, 'en', early));
    expect(model.gauge.projection).toBeNull();
    expect(model.projectionLines[0]).toBe(shellEn['energy.projection.withheld']);
    expect(model.projectionLines.join(' ')).toContain('61 days elapsed');
    expect(model.crossing?.willCross).toBe(false);
  });

  test('the crossing states the mechanism in rupees, both sides of it', () => {
    const block = crossingBlock(inputs());
    expect(block).not.toBeNull();
    expect(block!.boundaryUnits).toBe(500);
    expect(block!.willCross).toBe(true);
    expect(block!.cost.text).toContain('₹517');
    expect(block!.explanation).toContain('₹2,865');
    expect(block!.explanation).toContain('₹3,382');
    expect(block!.explanation).toContain('every unit');
    expect(block!.rateLine).toContain('₹7');
  });

  test('with no crossing figures anywhere, the screen says nothing about rupees', () => {
    const data = parseShellData(hubDocument(), []);
    const model = buildEnergyModel(inputs(LOCAL, 'en', data));
    expect(data.tariff.crossing).toBeNull();
    expect(model.crossing).toBeNull();
    // And still names the boundary, which it does know.
    expect(model.boundaryLine).toContain('500');
  });
});

// --------------------------------------------------------------- the omissions

describe('the absent fixed charge is disclosed, not papered over', () => {
  test('every screen showing the bill shows what the bill leaves out', () => {
    const energy = buildEnergyModel(inputs());
    const health = buildHealthModel(inputs());
    const home = buildHomeModel(inputs());

    for (const disclosure of [energy.omissions, health.monthly.omissions]) {
      expect(disclosure).not.toBeNull();
      expect(disclosure!.text).toContain(shellEn['energy.omission.fixed charge']);
      expect(disclosure!.text).toContain(shellEn['energy.omission.fuel surcharge']);
      expect(disclosure!.why).toContain('higher');
    }
    expect(home.cycle.disclosure).toContain(shellEn['energy.omission.fixed charge']);
  });

  test('a complete bill discloses nothing, so the sentence keeps its meaning', () => {
    expect(
      omissionsFor({
        units: 402,
        cycle: 'monthly',
        telescopic: true,
        bandRate: null,
        energyCharge: 2032,
        duty: 203.2,
        meterRent: 6,
        fixedCharge: 110,
        fuelSurcharge: 40,
        total: 2391.2,
        complete: true,
        omissions: [],
        confidence: 'measured',
        orderRef: 'ref',
        verified: true,
        effectiveRate: 5.05,
      }),
    ).toBeNull();
  });

  test('unverified rates are declared unverified', () => {
    expect(buildEnergyModel(inputs()).unverifiedLine).toBe(shellEn['energy.order.unverified']);
  });
});

// ---------------------------------------------------------------- the inverter

/** The same house, mid power cut: every figure estimated, a shed plan, no kWh. */
function onInverter(): ShellData {
  return fixture({
      energy: {
        mode: 'inverter',
        mode_reason: 'the mains-side sense reads 0 V while the meters are still talking',
        estimated: true,
        confidence: 'estimated',
        assumed_voltage_v: 230.0,
        grid_voltage_v: 0.0,
        overloaded: true,
        readings: {
          house_power: { value: 1240.0, confidence: 'estimated', unit: 'W' },
          battery_runtime: { value: 96.0, confidence: 'estimated', unit: 'min' },
          battery_fraction: { value: 0.62, confidence: 'estimated', unit: null },
        },
        disclosure:
          'Estimated. On the inverter’s modified sine wave the meters cannot measure voltage or power.',
        shed_plan: [
          {
            load: 'living_ac',
            label: 'Living room AC',
            room: 'living',
            kind: 'ac',
            switch_entity: 'sw_living.relay4',
            rank: 1,
            watts: 820.0,
            watts_confidence: 'estimated',
            watts_unit: 'W',
            minutes_gained: 143.0,
            runtime_after_min: 239.0,
            reason: 'the largest load the household said it could do without',
            advisory_only: true,
          },
          {
            load: 'geyser',
            label: 'Geyser',
            room: 'bath1',
            kind: 'geyser',
            switch_entity: null,
            rank: 2,
            watts: 3000.0,
            watts_confidence: 'estimated',
            watts_unit: 'W',
            minutes_gained: null,
            runtime_after_min: null,
            reason: 'no switch entity is mapped for this load',
            advisory_only: true,
          },
        ],
      },
    });
}

describe('the inverter block', () => {
  const onBattery = onInverter;

  test('it is absent on mains and present on battery', () => {
    expect(buildEnergyModel(inputs()).inverter).toBeNull();
    expect(buildEnergyModel(inputs(LOCAL, 'en', onBattery())).inverter).not.toBeNull();
  });

  test('runtime is an estimate, and it says so with the reason beside it', () => {
    const block = buildEnergyModel(inputs(LOCAL, 'en', onBattery())).inverter!;
    expect(block.runtimeIsEstimate).toBe(true);
    expect(block.runtimeLabel).toContain(formatMinutes(96));
    expect(block.disclosure).toContain('modified sine');
    expect(block.overloadedText).toBe(shellEn['energy.inverter.overloaded']);
  });

  test('an unknown runtime is not a zero', () => {
    const noBattery = onBattery();
    const stripped: ShellData = {
      ...noBattery,
      energy: { ...noBattery.energy, batteryRuntime: { value: null, confidence: 'unknown', unit: null } },
    };
    const block = buildEnergyModel(inputs(LOCAL, 'en', stripped)).inverter!;
    expect(block.runtimeLabel).toBe(shellEn['energy.inverter.runtime.unknown']);
  });

  test('shedding is advice, and a load with no switch cannot be pressed', () => {
    const block = buildEnergyModel(inputs(LOCAL, 'en', onBattery())).inverter!;
    expect(block.advisoryText).toBe(shellEn['energy.shed.advisory']);
    expect(block.shed[0]?.control.enabled).toBe(true);
    expect(block.shed[0]?.control.command).toEqual({
      kind: 'switch',
      key: 'sw_living.relay4',
      on: false,
    });
    expect(block.shed[1]?.control.enabled).toBe(false);
    expect(block.shed[1]?.control.disabledReason).toBe(st('error.no-such-entity'));
    expect(block.shed[0]?.watts.estimated).toBe(true);
  });
});

// -------------------------------------------------------------------- the rooms

describe('rooms', () => {
  test('presence has a word beside every dot', () => {
    const model = buildRoomsModel(inputs());
    const living = model.rooms.find((room) => room.room === 'living');
    expect(living?.tone).toBe('present');
    expect(living?.stateLabel).toBe(shellEn['rooms.presence.occupied']);
    const bed1 = model.rooms.find((room) => room.room === 'bed1');
    expect(bed1?.tone).toBe('absent');
    expect(bed1?.stateLabel).toBe(shellEn['rooms.presence.empty']);
  });

  test('a hold pill counts down when there is a deadline to count to', () => {
    const model = buildRoomsModel(inputs());
    const living = model.rooms.find((room) => room.room === 'living');
    const hold = living?.holds[0];
    expect(hold?.hasDeadline).toBe(true);
    // Sixty minutes to 19:20 from the fixture's 18:20.
    expect(hold?.remainingLabel).toBe(
      st('rooms.hold.remaining', { time: formatMinutes(60) }),
    );
    expect(hold?.release.command).toEqual({ kind: 'switch', key: 'sw_living.hold2', on: false });
  });

  test('a hold with no expiry does not invent one', () => {
    const model = buildRoomsModel(inputs());
    const bed1 = model.rooms.find((room) => room.room === 'bed1');
    expect(bed1?.holds[0]?.hasDeadline).toBe(false);
    expect(bed1?.holds[0]?.remainingLabel).toBe(shellEn['rooms.hold.untilReleased']);
    expect(
      holdRemainingSeconds({ key: 'k', label: 'l', target: 't', active: true, until: 'nonsense' }, NOW),
    ).toBeNull();
  });

  test('an unreadable switch is offered as on, not silently toggled', () => {
    const model = buildRoomsModel(inputs());
    const bed1 = model.rooms.find((room) => room.room === 'bed1');
    const toggle = bed1?.toggles[0];
    expect(toggle?.on).toBeNull();
    expect(toggle?.stateLabel).toBe(st('state.unknown'));
    // The device is not connected, so the control states that rather than
    // pretending a command would land.
    expect(toggle?.control.enabled).toBe(false);
    expect(toggle?.control.disabledReason).toBe(st('error.device-offline'));
  });

  test('switch everything off leaves the essential loads alone', () => {
    const commands = allOffCommands(inputs());
    const keys = commands.map((command) => (command.kind === 'switch' ? command.key : ''));
    expect(keys).toContain('sw_living.relay1');
    // The pooja lamp is essential and the fan is already off.
    expect(keys).not.toContain('sw_living.relay3');
    expect(keys).not.toContain('sw_living.relay2');
    expect(buildRoomsModel(inputs()).allOff.confirm?.body).toContain('essential');
  });

  test('the AC suggests drying when the room is humid rather than hot', () => {
    const model = buildRoomsModel(inputs());
    const ac = model.rooms.find((room) => room.room === 'living')?.ac;
    expect(ac?.drySuggestion).not.toBeNull();
    expect(ac?.drySuggestion?.control.command).toEqual({
      kind: 'climate',
      key: 'ir_living.climate',
      mode: 'dry',
    });
    expect(ac?.feelsLikeLabel).toContain('estimated');
  });

  test('it does not suggest drying a hot room, an unmeasured one, or one already drying', () => {
    const base = fixture().rooms.find((room) => room.room === 'living')!.ac!;
    expect(wantsDryMode(base)).toBe(true);
    expect(wantsDryMode({ ...base, indoorC: { value: 33, confidence: 'measured', unit: '°C' } })).toBe(
      false,
    );
    expect(wantsDryMode({ ...base, humidityPct: { value: null, confidence: 'unknown', unit: null } })).toBe(
      false,
    );
    expect(wantsDryMode({ ...base, mode: 'dry' })).toBe(false);
    expect(wantsDryMode({ ...base, power: false })).toBe(false);
  });

  test('an unconfirmed IR command is reported, and reported as not queued', () => {
    const ac = buildRoomsModel(inputs()).rooms.find((room) => room.room === 'living')?.ac;
    expect(ac?.unverifiedText).toBe(shellEn['rooms.ac.unverified']);
    expect(ac?.unverifiedText).toContain('Nothing was queued');
  });

  test('the setpoint steps within what a household unit accepts', () => {
    const ac = buildRoomsModel(inputs()).rooms.find((room) => room.room === 'living')?.ac;
    expect(ac?.warmer.command).toEqual({ kind: 'climate', key: 'ir_living.climate', setpointC: 23 });
    expect(ac?.cooler.command).toEqual({ kind: 'climate', key: 'ir_living.climate', setpointC: 21 });
  });

  test('a suggestion says nothing happens until somebody answers it', () => {
    const card = buildRoomsModel(inputs()).suggestions.cards[0];
    expect(card?.title).toContain('05:35');
    expect(card?.evidenceLabel).toBe(
      st('rooms.suggestions.evidence', { days: 9, window: 14 }),
    );
    expect(card?.nothingHappensText).toBe(shellEn['rooms.suggestions.nothingHappens']);
    expect(card?.accept.command).toEqual({
      kind: 'post',
      path: '/suggestions/geyser_morning_window/accept',
    });
  });

  test('quick toggles put the occupied rooms first and skip the essentials', () => {
    const toggles = quickToggles(inputs());
    expect(toggles[0]?.room).toBe('living');
    expect(toggles.map((toggle) => toggle.key)).not.toContain('sw_living.relay3');
  });
});

// ------------------------------------------------------------------- the health

describe('health', () => {
  test('a trend states the temperature it was normalised at', () => {
    const model = buildHealthModel(inputs());
    const deviation = model.appliances.find((a) => a.name === 'fridge')?.deviations[0];
    expect(deviation?.headline).toContain('23.5%');
    // One qualifier, on the whole claim rather than inside the number.
    expect(deviation?.headline).toContain('estimated');
    expect(deviation?.weatherText).toContain('29.4');
    expect(deviation?.shapeText).toBe(shellEn['health.trend.shape.trend']);
  });

  test('a change that was not weather-corrected says so instead', () => {
    const data = fixture();
    const patched: ShellData = {
      ...data,
      health: {
        ...data.health,
        appliances: data.health.appliances.map((appliance) =>
          appliance.name !== 'fridge'
            ? appliance
            : {
                ...appliance,
                deviations: appliance.deviations.map((deviation) => ({
                  ...deviation,
                  normalised: false,
                })),
              },
        ),
      },
    };
    const model = buildHealthModel(inputs(LOCAL, 'en', patched));
    const fridge = model.appliances.find((appliance) => appliance.name === 'fridge');
    expect(fridge?.deviations[0]?.weatherText).toBe(shellEn['health.trend.notNormalised']);
  });

  test('"not watching" is not the same as "nothing wrong", and says why', () => {
    const model = buildHealthModel(inputs());
    const pump = model.appliances.find((appliance) => appliance.name === 'pump');
    expect(pump?.deviations).toEqual([]);
    expect(pump?.notWatchedText).toContain('20 are needed');
  });

  test('dismissing takes one of four reasons and posts it', () => {
    const model = buildHealthModel(inputs());
    const row = model.appliances.find((a) => a.name === 'fridge')?.deviations[0];
    expect(row?.dismissOptions.map((option) => option.reason)).toEqual([...DISMISS_REASONS]);
    expect(row?.dismissOptions[0]?.control.command).toEqual({
      kind: 'post',
      path: '/health/fridge/dismiss',
      body: { metric: 'duty_cycle', reason: 'expected' },
    });
    expect(row?.dismissed).toBe(false);
  });

  test('a finding already dismissed does not ask again', () => {
    const data = fixture();
    const patched: ShellData = {
      ...data,
      health: { ...data.health, dismissed: { 'fridge:duty_cycle': 'expected' } },
    };
    const row = buildHealthModel(inputs(LOCAL, 'en', patched)).appliances.find(
      (a) => a.name === 'fridge',
    )?.deviations[0];
    expect(row?.dismissed).toBe(true);
  });

  test('the threshold snaps to the step and stays inside its range', () => {
    const at = (value: number): number => {
      const command = thresholdControl(inputs(), value).command as unknown as {
        body: { threshold_pct: number };
      };
      return command.body.threshold_pct;
    };
    expect(at(23)).toBe(25);
    expect(at(0)).toBe(5);
    expect(at(1000)).toBe(60);
  });

  test('the monthly report compares against the last finished cycle', () => {
    const model = buildHealthModel(inputs());
    expect(model.monthly.previousLabel).toContain('388');
    expect(model.monthly.unitsLabel).toContain('402');
  });
});

// ----------------------------------------------------------------- the guardian

describe('guardian', () => {
  test('vacancy, the dry-cycle log and the humidity readings', () => {
    const model = buildGuardianModel(inputs());
    expect(model.vacancy.headline).toBe(shellEn['guardian.vacant']);
    expect(model.vacancy.watchingText).toBe(shellEn['guardian.watching']);
    expect(model.humidity.rows.map((row) => row.room)).toEqual(['bed2', 'living']);
    expect(model.humidity.rows[0]?.value.text).toBe('79%');
    // Newest first, and the running cycle says it is running rather than
    // showing an end time it does not have.
    expect(model.dry.rows[0]?.running).toBe(false);
    const running = model.dry.rows.find((row) => row.running);
    expect(running?.whenLabel).toBe(st('guardian.dry.running', { room: 'bed2' }));
    expect(running?.changeLabel).toContain('Unknown');
  });

  test('a visit shows who, when, and whether anything agreed', () => {
    const visit = buildGuardianModel(inputs()).visits.rows[0];
    expect(visit?.whenLabel).toContain('caretaker_ravi');
    expect(visit?.corroborated).toBe(true);
    expect(visit?.corroborationLabel).toBe(shellEn['guardian.visit.corroborated']);
    expect(visit?.durationLabel).toBe(
      st('guardian.visit.duration', { duration: formatMinutes(45) }),
    );
  });

  test('a photo with no timestamp is shown without one', () => {
    const photos = buildGuardianModel(inputs()).visits.rows[0]?.photos ?? [];
    expect(photos[0]?.hasTimestamp).toBe(true);
    expect(photos[1]?.hasTimestamp).toBe(false);
    expect(photos[1]?.takenLabel).toContain(st('state.unknown'));
  });

  test('an uncorroborated visit is called out rather than smoothed over', () => {
    const data = fixture();
    const patched: ShellData = {
      ...data,
      guardian: {
        ...data.guardian,
        visits: data.guardian.visits.map((visit) => ({ ...visit, corroborated: false })),
      },
    };
    expect(buildGuardianModel(inputs(LOCAL, 'en', patched)).visits.rows[0]?.corroborationLabel).toBe(
      shellEn['guardian.visit.uncorroborated'],
    );
  });

  test('a leak says whether the water was actually stopped', () => {
    const leaks = buildGuardianModel(inputs()).leaks;
    expect(leaks.rows[0]?.entryLabel).toContain('utility');
    expect(leaks.rows[0]?.mainLabel).toBe(shellEn['guardian.leak.mainShut']);
    expect(leaks.valveStateLabel).toBe(shellEn['guardian.valve.shut']);
  });

  test('the valve is behind a confirmation that states the consequence', () => {
    const view = valveControl(inputs());
    // The main is shut, so the offered action is to open it.
    expect(view.command).toEqual({ kind: 'switch', key: 'util.valve_main', on: true });
    expect(view.confirm?.title).toBe(shellEn['guardian.valve.confirm.open.title']);
    expect(view.confirm?.body).toContain('leak is still there');
    expect(view.confirm?.cancelLabel).toBe(st('common.cancel'));
  });

  test('shutting an open valve inverts correctly on an active-low valve', () => {
    const data = fixture();
    const patched = (mainShut: boolean, openState: boolean): ShellData => ({
      ...data,
      guardian: { ...data.guardian, mainShut, valveOpenState: openState },
    });
    expect(valveControl(inputs(LOCAL, 'en', patched(false, true))).command).toEqual({
      kind: 'switch',
      key: 'util.valve_main',
      on: false,
    });
    expect(valveControl(inputs(LOCAL, 'en', patched(false, false))).command).toEqual({
      kind: 'switch',
      key: 'util.valve_main',
      on: true,
    });
  });

  test('with no valve entity the control is disabled and says why', () => {
    const data = fixture();
    const patched: ShellData = {
      ...data,
      guardian: { ...data.guardian, mainValveEntity: null },
    };
    const view = valveControl(inputs(LOCAL, 'en', patched));
    expect(view.enabled).toBe(false);
    expect(view.command).toBeNull();
    expect(view.disabledReason).toBe(shellEn['guardian.valve.unavailable']);
  });

  test('occupancy simulation shows what it learned and what it will do', () => {
    const row = buildGuardianModel(inputs()).simulation.rows[0];
    expect(row?.stateLabel).toBe(st('guardian.simulation.on', { target: 'sw_living.relay1' }));
    expect(row?.planLabel).toContain(hhmm('2026-08-07T19:10:00+05:30'));
    expect(row?.learnedLabel).toBe(st('guardian.simulation.learned', { slots: 14 }));
  });
});

// -------------------------------------------------------------- offline gating

describe('offline, controls are disabled rather than greyed', () => {
  test('every control on every screen is disabled with a reason', () => {
    const controls: ControlView[] = [];
    for (const build of MODEL_BUILDERS) {
      collectControls(build(inputs(OFFLINE)), controls);
    }
    // Energy carries controls only during a power cut -- the shed list -- so
    // the battery document is swept too rather than being quietly skipped.
    collectControls(
      buildEnergyModel(inputs(OFFLINE, 'en', onInverter())),
      controls,
    );
    expect(controls.length).toBeGreaterThan(10);
    for (const view of controls) {
      expect({ id: view.id, enabled: view.enabled }).toEqual({ id: view.id, enabled: false });
      expect(view.disabledReason).not.toBeNull();
    }
    // Every screen contributes at least one, so none of them is being missed.
    for (const build of MODEL_BUILDERS) {
      expect({
        model: build.name,
        controls: collectControls(build(inputs(OFFLINE))).length > 0,
      }).toEqual({ model: build.name, controls: build !== buildEnergyModel });
    }
  });

  test('the same controls are live on a local link', () => {
    const live = collectControls(buildRoomsModel(inputs(LOCAL))).filter(
      (view) => view.command !== null,
    );
    expect(live.length).toBeGreaterThan(0);
    expect(live.every((view) => view.enabled)).toBe(true);
  });

  test('the offline reason is the connection one, in both languages', () => {
    for (const locale of ['en', 'ml'] as const) {
      const view = buildRoomsModel(inputs(OFFLINE, locale)).allOff;
      expect(view.disabledReason).toBe(st('control.disabled', undefined, { locale }));
    }
  });

  test('a control that cannot exist beats the offline message with the truer one', () => {
    const data = fixture();
    const patched: ShellData = {
      ...data,
      guardian: { ...data.guardian, mainValveEntity: null },
    };
    expect(valveControl(inputs(OFFLINE, 'en', patched)).disabledReason).toBe(
      shellEn['guardian.valve.unavailable'],
    );
  });

  test('the threshold slider is disabled with the connection state', () => {
    expect(buildHealthModel(inputs(OFFLINE)).threshold.enabled).toBe(false);
    expect(buildHealthModel(inputs(LOCAL)).threshold.enabled).toBe(true);
    expect(thresholdControl(inputs(OFFLINE), 30).enabled).toBe(false);
  });

  test('the banner says which of the three states the app is in', () => {
    expect(buildHomeModel(inputs(LOCAL)).banner).toBeNull();
    expect(buildHomeModel(inputs(OFFLINE)).banner?.tone).toBe('offline');
    expect(buildHomeModel(inputs(statusFor('remote'))).banner?.tone).toBe('remote');
  });

  test('a control built with no command cannot be enabled by any status', () => {
    const view = control({
      id: 'test',
      labelKey: 'common.ok',
      status: LOCAL,
      command: null,
    });
    expect(view.enabled).toBe(false);
    expect(view.disabledReason).toBe(st('error.bad-key'));
  });
});

// ----------------------------------------------------------------- dispatching

describe('a press goes down one path', () => {
  interface Recorded {
    readonly method: string;
    readonly args: readonly unknown[];
  }

  function fakeClient(fail?: Error): { client: VeyvizClient; calls: Recorded[] } {
    const calls: Recorded[] = [];
    const result = (key: string): CommandResult => ({
      key,
      state: { value: true, available: true },
      roundTripMs: 12,
    });
    const record = (method: string, ...args: unknown[]): Promise<CommandResult> => {
      calls.push({ method, args });
      if (fail !== undefined) {
        return Promise.reject(fail);
      }
      return Promise.resolve(result(String(args[0])));
    };
    const client = {
      setSwitch: (key: string, on: boolean) => record('setSwitch', key, on),
      setNumber: (key: string, value: number) => record('setNumber', key, value),
      pressButton: (key: string) => record('pressButton', key),
      command: (key: string, fields: Record<string, unknown>) => record('command', key, fields),
      rest: {
        post: (path: string, body: unknown) => {
          calls.push({ method: 'post', args: [path, body] });
          return Promise.resolve({});
        },
        get: (path: string) => {
          calls.push({ method: 'get', args: [path] });
          return Promise.resolve({});
        },
      },
      alerts: () => Promise.resolve(ALERTS),
    } as unknown as VeyvizClient;
    return { client, calls };
  }

  test('each command kind lands on the client method that owns it', async () => {
    const { client, calls } = fakeClient();
    await dispatch(client, { kind: 'switch', key: 'sw.relay1', on: false });
    await dispatch(client, { kind: 'number', key: 'num.x', value: 3 });
    await dispatch(client, { kind: 'button', key: 'btn.y' });
    await dispatch(client, { kind: 'climate', key: 'ir.z', power: true, setpointC: 24, mode: 'dry' });
    await dispatch(client, { kind: 'post', path: '/health/threshold', body: { threshold_pct: 25 } });
    expect(calls.map((call) => call.method)).toEqual([
      'setSwitch',
      'setNumber',
      'pressButton',
      'command',
      'post',
    ]);
    expect(calls[3]?.args[1]).toEqual({ state: true, mode: 'dry', setpoint_c: 24 });
  });

  test('a disabled control is refused rather than sent anyway', async () => {
    const { client, calls } = fakeClient();
    const view = buildRoomsModel(inputs(OFFLINE)).allOff;
    await expect(dispatchControl(client, view)).rejects.toBeInstanceOf(ControlUnavailableError);
    expect(calls).toEqual([]);
  });

  test('switch everything off stops at the first failure and says how far it got', async () => {
    const good = fakeClient();
    const commands = allOffCommands(inputs());
    const outcome = await dispatchBatch(good.client, commands);
    expect(outcome.failed).toBeNull();
    expect(outcome.sent).toHaveLength(commands.length);

    const bad = fakeClient(new ControlUnavailableError());
    const failed = await dispatchBatch(bad.client, commands);
    expect(failed.sent).toEqual([]);
    expect(failed.failed).toEqual(commands[0]);
    expect(failed.error).toBeInstanceOf(ControlUnavailableError);
  });

  test('a batch of one command per switch is what "everything off" is', () => {
    const commands: ShellCommand[] = allOffCommands(inputs());
    expect(commands.every((command) => command.kind === 'switch')).toBe(true);
  });

  test('the shell document is read over REST, alerts included', async () => {
    const { client, calls } = fakeClient();
    const source = new RestShellDataSource(client);
    const data = await source.load();
    expect(calls[0]).toEqual({ method: 'get', args: [SHELL_PATH] });
    expect(data.alerts).toEqual(ALERTS);
    // An empty body is a document of empty sections, not a crash.
    expect(data.rooms).toEqual([]);
  });

  test('a static source hands back what it was given', async () => {
    const data = fixture();
    await expect(new StaticShellDataSource(data).load()).resolves.toBe(data);
  });
});

// ------------------------------------------------------------------ navigation

describe('the tab bar', () => {
  test('five tabs, each with a catalogue key rather than a word', () => {
    expect(TABS.map((tab) => tab.id)).toEqual(['home', 'energy', 'rooms', 'health', 'guardian']);
    for (const tab of TABS) {
      expect(hasShellKey(tab.labelKey)).toBe(true);
      expect(tabLabel(tab, 'ml')).not.toBe(tabLabel(tab, 'en'));
    }
  });

  test('badges are claims on attention, and money is not one', () => {
    const data = fixture();
    // One SAFETY alert (the leak). The slab warning is FINANCIAL and does not
    // badge Home, because money never interrupts.
    expect(badgeCount('home', data)).toBe(1);
    expect(badgeCount('energy', data)).toBe(1);
    expect(badgeCount('rooms', data)).toBe(1);
    expect(badgeCount('health', data)).toBe(1);
    // The leak's valve was shut, so nothing is still running.
    expect(badgeCount('guardian', data)).toBe(0);
  });

  test('a dismissed finding stops badging', () => {
    const data = fixture();
    const patched: ShellData = {
      ...data,
      health: { ...data.health, dismissed: { 'fridge:duty_cycle': 'expected' } },
    };
    expect(badgeCount('health', patched)).toBe(0);
  });
});

// ------------------------------------------------------------------------- i18n

describe('English and Malayalam', () => {
  test('both shell catalogues carry the same keys', () => {
    expect(Object.keys(shellMl).sort()).toEqual(Object.keys(shellEn).sort());
    expect(SHELL_KEYS.length).toBeGreaterThan(100);
  });

  test('nothing is blank, and every placeholder survives translation', () => {
    const placeholders = (template: string): string[] =>
      [...template.matchAll(/\{(\w+)\}/g)].map((match) => match[1] as string).sort();
    for (const key of SHELL_KEYS) {
      expect(shellEn[key].trim().length).toBeGreaterThan(0);
      expect(shellMl[key].trim().length).toBeGreaterThan(0);
      expect({ key, params: placeholders(shellMl[key]) }).toEqual({
        key,
        params: placeholders(shellEn[key]),
      });
    }
  });

  test('nothing was left in English by accident', () => {
    // Three keys are a bare placeholder and a symbol. Their content is the
    // hub's own sentence or a number, and "translating" the wrapper would mean
    // inventing punctuation around text that is already in one language or the
    // other.
    const identicalIsCorrect = new Set<string>([
      'energy.projection.withheld.why',
      'energy.inverter.reason',
      'health.threshold.value',
    ]);
    const copied = SHELL_KEYS.filter(
      (key) => shellMl[key] === shellEn[key] && !identicalIsCorrect.has(key),
    );
    expect(copied).toEqual([]);
  });

  test('the Malayalam is in Malayalam script', () => {
    const script = /[ഀ-ൿ]/;
    for (const key of [
      'shell.offline.banner',
      'energy.crossing.explain',
      'rooms.hold.untilReleased',
      'health.dismiss.title',
      'guardian.valve.confirm.shut.body',
    ] as const) {
      expect(shellMl[key]).toMatch(script);
    }
  });

  test('every screen renders in Malayalam, with no English left in the frame', () => {
    const script = /[ഀ-ൿ]/;
    for (const build of MODEL_BUILDERS) {
      const english = collectStrings(build(inputs(LOCAL, 'en')));
      const malayalam = collectStrings(build(inputs(LOCAL, 'ml')));
      expect(malayalam.length).toBe(english.length);
      const changed = malayalam.filter((line, index) => line !== english[index]);
      expect(changed.length).toBeGreaterThan(5);
      expect(changed.some((line) => script.test(line))).toBe(true);
    }
  });

  test('`st` falls through to the core catalogue and never returns blank', () => {
    expect(st('common.cancel')).toBe('Cancel');
    expect(st('nav.home')).toBe('Home');
    expect(st('nav.home', undefined, { locale: 'ml' })).toBe(shellMl['nav.home']);
    expect(st('no.such.key.anywhere')).toBe('no.such.key.anywhere');
    expect(st('energy.cycle.units', { units: '402' })).toContain('402');
    // A placeholder with no value stays visible rather than leaving a hole.
    expect(st('energy.cycle.units')).toContain('{units}');
  });

  test('minutes read the way a person says them, and unknown stays unknown', () => {
    expect(formatMinutes(45)).toBe('45 min');
    expect(formatMinutes(96)).toBe('1 h 36 min');
    expect(formatMinutes(null)).toBe(st('state.unknown'));
    expect(formatMinutes(-4)).toBe(st('state.unknown'));
  });

  test('switching the app locale switches the screens', () => {
    expect(getLocale()).toBe('en');
    setLocale('ml');
    const model = buildHomeModel({ data: fixture(), status: LOCAL, now: NOW });
    expect(model.title).toBe(shellMl['home.title']);
    setLocale('en');
  });
});

// ------------------------------------------------- no hardcoded strings, at all

/**
 * The scan.
 *
 * A user-visible sentence that never went through a catalogue is invisible to
 * `tsc` and easy to miss in review, and it reaches the customer as one English
 * line in the middle of a Malayalam screen -- or, on the failure messages, as
 * the one sentence they needed and could not read. So it is a test.
 *
 * The detector is deliberately crude and deliberately loud: any literal
 * containing two adjacent words of two or more letters is prose. Comments are
 * stripped first, catalogue keys are allowed, and the catalogues themselves are
 * not scanned -- they are the one place prose belongs.
 */

const SCAN_ROOTS = ['screens', 'components', 'navigation'].map((name) =>
  path.join(__dirname, '..', 'src', name),
);

const SCAN_EXEMPT = [path.join('components', 'i18n')];

function sourceFiles(root: string): string[] {
  const out: string[] = [];
  const walk = (directory: string): void => {
    for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
      const full = path.join(directory, entry.name);
      if (entry.isDirectory()) {
        walk(full);
      } else if (entry.name.endsWith('.ts') || entry.name.endsWith('.tsx')) {
        out.push(full);
      }
    }
  };
  walk(root);
  return out.filter((file) => !SCAN_EXEMPT.some((exempt) => file.includes(exempt)));
}

export function stripComments(source: string): string {
  return source.replace(/\/\*[\s\S]*?\*\//g, ' ').replace(/(^|[^:"'`\\])\/\/[^\n]*/g, '$1');
}

/** Literals in a source file that read as prose rather than as identifiers. */
export function proseLiterals(source: string): string[] {
  const stripped = stripComments(source);
  const literals: string[] = [];
  const pattern = /'((?:[^'\\\n]|\\.)*)'|"((?:[^"\\\n]|\\.)*)"|`((?:[^`\\]|\\.)*)`/g;
  let match: RegExpExecArray | null = pattern.exec(stripped);
  while (match !== null) {
    // `${...}` holes are code, not text: a template's prose is what is left
    // once the interpolations are taken out of it.
    const text = (match[1] ?? match[2] ?? match[3] ?? '').replace(/\$\{[^}]*\}/g, ' ');
    // Two adjacent words is prose. `space-between`, `sw_living.relay1`,
    // `rgba(23, 21, 18, 0.45)` and every catalogue key are not.
    if (/[A-Za-z]{2,}\s+[A-Za-z]{2,}/.test(text) && !hasShellKey(text)) {
      literals.push(text);
    }
    match = pattern.exec(stripped);
  }
  return literals;
}

describe('no user-visible string escapes the catalogues', () => {
  test('the detector finds prose, and does not fire on code', () => {
    expect(proseLiterals("const a = 'Switch everything off';")).toEqual(['Switch everything off']);
    expect(proseLiterals('<Text>{"Water in the utility room"}</Text>')).toEqual([
      'Water in the utility room',
    ]);
    expect(proseLiterals("const s = 'space-between';")).toEqual([]);
    expect(proseLiterals("const k = 'rooms.hold.release';")).toEqual([]);
    expect(proseLiterals("const c = 'rgba(23, 21, 18, 0.45)';")).toEqual([]);
    expect(proseLiterals("// a comment with several words in it\nconst x = 1;")).toEqual([]);
    expect(proseLiterals("/* a block comment with words */\nconst x = 1;")).toEqual([]);
  });

  test('every screen, component and navigation file is clean', () => {
    const offences: string[] = [];
    for (const root of SCAN_ROOTS) {
      for (const file of sourceFiles(root)) {
        for (const literal of proseLiterals(fs.readFileSync(file, 'utf8'))) {
          offences.push(`${path.relative(path.join(__dirname, '..'), file)}: ${literal}`);
        }
      }
    }
    expect(offences).toEqual([]);
  });

  test('the scan is actually looking at the files it claims to', () => {
    const scanned = SCAN_ROOTS.flatMap(sourceFiles);
    expect(scanned.length).toBeGreaterThanOrEqual(15);
    expect(scanned.filter((file) => file.endsWith('.tsx')).length).toBeGreaterThanOrEqual(7);
    expect(scanned.some((file) => file.includes('i18n'))).toBe(false);
  });
});
