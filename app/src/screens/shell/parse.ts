/**
 * The hub's JSON, read once.
 *
 * Every reader here is total: it takes `unknown` and returns a value of the
 * declared type, whatever arrives. That is not defensive habit, it is the
 * product requirement. A hub upgraded ahead of the app must not blank a
 * customer's Guardian screen, and an app upgraded ahead of a hub must not crash
 * on a field the hub does not send yet -- it must show what it has and be
 * honest about the rest.
 *
 * TWO RULES THAT ARE NOT NEGOTIABLE HERE
 * --------------------------------------
 * 1. **A missing number is `null`, never `0`.** `readMeasured` returns
 *    `{value: null, confidence: 'unknown'}` for anything that is not a finite
 *    number, and forces the confidence to `unknown` when the value is missing
 *    even if the hub said otherwise. A confident `null` is a contradiction and
 *    the only safe reading of it is "we do not know".
 * 2. **An unrecognised confidence is `estimated`, not `measured`.** If a future
 *    hub invents a fourth level, the app must under-claim rather than
 *    over-claim. Rendering something as measured because its label was not
 *    recognised is exactly the failure `Confidence` exists to prevent.
 */

import {
  asArray,
  asBoolean,
  asNullableNumber,
  asNullableString,
  asNumber,
  asRecord,
  asString,
  asTriState,
} from '../../api/coerce';
import type { Alert } from '../../api/types';
import type {
  AcPendingView,
  AcView,
  ApplianceView,
  BillView,
  ChangeShape,
  CircuitCostView,
  ClosedCycleView,
  ConfidenceLevel,
  CrossingView,
  CycleName,
  DeviationView,
  DryCycleView,
  EnergyView,
  GuardianView,
  HealthView,
  HoldView,
  HouseModeName,
  HouseView,
  LeakView,
  Measured,
  PhotoView,
  RoomHumidityView,
  RoomStateName,
  RoomView,
  ShedCandidateView,
  ShellData,
  SimulationChannelView,
  SimulationSlotView,
  SuggestionPatternView,
  SuggestionView,
  SupplyMode,
  SwitchView,
  TariffView,
  VisitView,
} from './types';

// ---------------------------------------------------------------- primitives
//
// One home, in `src/api/coerce.ts`, shared with the API client and with the
// Business shell. Re-exported here because every reader below and every test
// of this module names them through `shell/parse`, and because a screen should
// not have to know which folder a total function lives in.

export {
  asArray,
  asBoolean,
  asNullableNumber,
  asNullableString,
  asNumber,
  asRecord,
  asString,
  asTriState,
} from '../../api/coerce';

export function readConfidence(value: unknown): ConfidenceLevel {
  if (value === 'measured') return 'measured';
  if (value === 'unknown') return 'unknown';
  // Anything else -- including a level this app has never heard of -- is an
  // estimate. Under-claiming is the only safe direction to be wrong in.
  return 'estimated';
}

/**
 * A number with its confidence.
 *
 * Accepts either the hub's `{value, confidence, unit}` shape or a bare number,
 * because `EnergyModule.snapshot()` nests and `ClimateModule.snapshot()` does
 * not, and the difference is not worth a second reader.
 */
export function readMeasured(value: unknown, fallbackConfidence?: ConfidenceLevel): Measured {
  if (typeof value === 'number') {
    return Number.isFinite(value)
      ? { value, confidence: fallbackConfidence ?? 'measured', unit: null }
      : unknownMeasured();
  }
  if (value === null || value === undefined) {
    return unknownMeasured();
  }
  const record = asRecord(value);
  const raw = asNullableNumber(record['value']);
  if (raw === null) {
    return unknownMeasured();
  }
  const stated = record['confidence'];
  return {
    value: raw,
    confidence: stated === undefined ? (fallbackConfidence ?? 'measured') : readConfidence(stated),
    unit: asNullableString(record['unit']),
  };
}

export function unknownMeasured(): Measured {
  return { value: null, confidence: 'unknown', unit: null };
}

function readCycle(value: unknown): CycleName {
  return value === 'bi_monthly' ? 'bi_monthly' : 'monthly';
}

function readHouseMode(value: unknown): HouseModeName {
  switch (value) {
    case 'home_awake':
    case 'home_asleep':
    case 'away':
    case 'vacant':
      return value;
    default:
      return 'unknown';
  }
}

function readRoomState(value: unknown): RoomStateName {
  switch (value) {
    case 'empty':
    case 'transient':
    case 'occupied':
    case 'grace':
      return value;
    default:
      return 'unknown';
  }
}

function readShape(value: unknown): ChangeShape {
  switch (value) {
    case 'trend':
    case 'step':
    case 'steady':
      return value;
    default:
      return 'unknown';
  }
}

// -------------------------------------------------------------------- tariff

export function readBill(value: unknown): BillView | null {
  if (value === null || value === undefined) {
    return null;
  }
  const record = asRecord(value);
  if (Object.keys(record).length === 0) {
    return null;
  }
  const omissions = asArray(record['omissions']).map((item) => asString(item));
  return {
    units: asNumber(record['units'], 0),
    cycle: readCycle(record['cycle']),
    telescopic: asBoolean(record['telescopic'], true),
    bandRate: asNullableNumber(record['band_rate_inr_per_unit']),
    energyCharge: asNumber(record['energy_charge_inr'], 0),
    duty: asNumber(record['duty_inr'], 0),
    meterRent: asNumber(record['meter_rent_inr'], 0),
    fixedCharge: asNullableNumber(record['fixed_charge_inr']),
    fuelSurcharge: asNullableNumber(record['fuel_surcharge_inr']),
    total: asNumber(record['total_inr'], 0),
    complete: asBoolean(record['complete'], omissions.length === 0),
    omissions,
    // A bill missing a component is an estimate whatever else it says.
    confidence: omissions.length > 0 ? 'estimated' : readConfidence(record['confidence']),
    orderRef: asString(record['order_ref']),
    verified: asBoolean(record['verified_against_gazette'], false),
    effectiveRate: asNullableNumber(record['effective_rate_inr_per_unit']),
  };
}

function readCrossing(value: unknown): CrossingView | null {
  const record = asRecord(value);
  const boundary = asNullableNumber(record['boundary_units']);
  const cost = asNullableNumber(record['crossing_cost_inr']);
  if (boundary === null || cost === null) {
    return null;
  }
  return {
    boundaryUnits: boundary,
    chargeAtBoundary: asNumber(record['energy_charge_at_boundary_inr'], 0),
    chargeOneOver: asNumber(record['energy_charge_one_unit_over_inr'], 0),
    cost,
    bandRate: asNullableNumber(record['band_rate_inr_per_unit']),
  };
}

/**
 * The crossing figures out of a `slab_warning` alert.
 *
 * `TariffModule.snapshot()` does not carry them today; `TariffModule._warn`
 * puts every one of them in the alert's detail. Reading them from there means
 * the gauge shows the same rupee figure the customer was warned with, rather
 * than a second one computed in the app.
 */
export function crossingFromAlerts(alerts: readonly Alert[]): CrossingView | null {
  for (let index = alerts.length - 1; index >= 0; index -= 1) {
    const alert = alerts[index];
    if (alert === undefined || alert.type !== 'slab_warning') {
      continue;
    }
    const crossing = readCrossing(alert.detail);
    if (crossing !== null) {
      return crossing;
    }
  }
  return null;
}

export function readTariff(value: unknown): TariffView {
  const record = asRecord(value);
  const confidence = readConfidence(record['confidence']);
  const usable = confidence !== 'unknown';
  const projected = asNullableNumber(record['projected_units']);
  return {
    unitsSoFar: asNumber(record['units_so_far'], 0),
    // A projection the hub declared unusable is not a number the app may show.
    projectedUnits: usable ? projected : null,
    lowerUnits: usable ? asNullableNumber(record['projection_low_units']) : null,
    upperUnits: usable ? asNullableNumber(record['projection_high_units']) : null,
    elapsedDays: asNumber(record['elapsed_days'], 0),
    cycleDays: asNumber(record['cycle_days'], 0),
    dailyRate: asNullableNumber(record['daily_rate_units']),
    confidence,
    cycle: readCycle(record['cycle']),
    withheldBecause: asString(record['projection_withheld_because']),
    boundaries: asArray(record['boundaries']).map((item) => asNumber(item, 0)),
    nextBoundaryUnits: asNullableNumber(record['next_boundary_units']),
    warnedBoundaries: asArray(record['warned_boundaries']).map((item) => asNumber(item, 0)),
    billSoFar: readBill(record['bill_so_far']),
    projectedBill: usable ? readBill(record['projected_bill']) : null,
    crossing: readCrossing(record['crossing']),
    unitsToday: asNullableNumber(record['units_today']),
    costToday:
      record['cost_today_inr'] === undefined
        ? null
        : readMeasured(record['cost_today_inr'], 'estimated'),
    history: asArray(record['history']).map(readClosedCycle),
  };
}

function readClosedCycle(value: unknown): ClosedCycleView {
  const record = asRecord(value);
  return {
    cycleStart: asNullableString(record['cycle_start']),
    cycleEnd: asNullableString(record['cycle_end']),
    units: asNumber(record['units'], 0),
    bill: readBill(record['bill']),
  };
}

// -------------------------------------------------------------------- energy

function readSupplyMode(value: unknown): SupplyMode {
  return value === 'grid' || value === 'inverter' ? value : 'unknown';
}

function readShedCandidate(value: unknown): ShedCandidateView {
  const record = asRecord(value);
  return {
    load: asString(record['load']),
    label: asString(record['label'], asString(record['load'])),
    room: asNullableString(record['room']),
    kind: asNullableString(record['kind']),
    switchEntity: asNullableString(record['switch_entity']),
    rank: asNumber(record['rank'], 0),
    watts: {
      value: asNullableNumber(record['watts']),
      confidence:
        asNullableNumber(record['watts']) === null
          ? 'unknown'
          : readConfidence(record['watts_confidence']),
      unit: asNullableString(record['watts_unit']),
    },
    minutesGained: asNullableNumber(record['minutes_gained']),
    runtimeAfterMin: asNullableNumber(record['runtime_after_min']),
    reason: asString(record['reason']),
    advisoryOnly: asBoolean(record['advisory_only'], true),
  };
}

export function readEnergy(value: unknown): EnergyView {
  const record = asRecord(value);
  const estimated = asBoolean(record['estimated'], false);
  const fallback: ConfidenceLevel = estimated ? 'estimated' : 'measured';
  const readings: Record<string, Measured> = {};
  for (const [name, raw] of Object.entries(asRecord(record['readings']))) {
    readings[name] = readMeasured(raw, fallback);
  }
  const cost = asRecord(record['cost']);
  const circuits: CircuitCostView[] = Object.entries(asRecord(cost['circuits']))
    .map(([name, raw]) => {
      const circuit = asRecord(raw);
      return {
        name,
        kwh: asNumber(circuit['kwh'], 0),
        share: asNumber(circuit['share'], 0),
        rupees: asNumber(circuit['rupees'], 0),
      };
    })
    .sort((a, b) => b.rupees - a.rupees || a.name.localeCompare(b.name));
  return {
    mode: readSupplyMode(record['mode']),
    modeReason: asString(record['mode_reason']),
    estimated,
    confidence: readConfidence(record['confidence']),
    assumedVoltage: asNullableNumber(record['assumed_voltage_v']),
    gridVoltage: asNullableNumber(record['grid_voltage_v']),
    overloaded: asBoolean(record['overloaded'], false),
    disclosure: asString(record['disclosure']),
    readings,
    housePower: readings['house_power'] ?? unknownMeasured(),
    batteryRuntime: readings['battery_runtime'] ?? unknownMeasured(),
    batteryFraction: readings['battery_fraction'] ?? unknownMeasured(),
    costUnits: asNullableNumber(cost['units']),
    costEnergyCharge: asNullableNumber(cost['energy_charge_inr']),
    costConfidence: readConfidence(cost['confidence']),
    costDisclosure: asString(cost['disclosure']),
    circuits,
    shedPlan: asArray(record['shed_plan']).map(readShedCandidate),
  };
}

// --------------------------------------------------------------------- house

export function readHouse(value: unknown): HouseView {
  const record = asRecord(value);
  const rooms: Record<string, RoomStateName> = {};
  for (const [room, state] of Object.entries(asRecord(record['rooms']))) {
    rooms[room] = readRoomState(state);
  }
  return {
    mode: readHouseMode(record['mode']),
    modeSince: asNullableString(record['mode_since']),
    armed: asBoolean(record['armed'], false),
    bodies: asNullableNumber(record['bodies']),
    rooms,
  };
}

// --------------------------------------------------------------------- rooms

function readSwitch(value: unknown): SwitchView {
  const record = asRecord(value);
  return {
    key: asString(record['key']),
    label: asString(record['label'], asString(record['key'])),
    kind: asNullableString(record['kind']),
    on: asTriState(record['on']),
    available: asBoolean(record['available'], record['on'] !== null),
    essential: asBoolean(record['essential'], false),
  };
}

function readHold(value: unknown): HoldView {
  const record = asRecord(value);
  return {
    key: asString(record['key']),
    label: asString(record['label'], asString(record['target'])),
    target: asString(record['target']),
    active: asBoolean(record['active'], false),
    until: asNullableString(record['until']),
  };
}

function readAcPending(value: unknown): AcPendingView | null {
  if (value === null || value === undefined) {
    return null;
  }
  const record = asRecord(value);
  if (Object.keys(record).length === 0) {
    return null;
  }
  return {
    sentAt: asNullableString(record['sent_at']),
    attempts: asNumber(record['attempts'], 0),
    resolved: asBoolean(record['resolved'], false),
    verified: asBoolean(record['verified'], false),
  };
}

export function readAc(unit: string, value: unknown): AcView {
  const record = asRecord(value);
  const command = asRecord(record['command']);
  return {
    unit,
    room: asString(record['room']),
    key: asNullableString(record['key']),
    transport: asString(record['transport']),
    power: asTriState(command['power']),
    mode: asNullableString(command['mode']),
    setpointC: asNullableNumber(command['setpoint_c']),
    fan: asNullableString(command['fan']),
    powerW: readMeasured(record['power_w']),
    indoorC: readMeasured(record['indoor_c']),
    // The heat index is a formula over two measurements, so it is derived --
    // and the hub says so. It is never presented as a thermometer reading.
    heatIndexC: readMeasured(record['heat_index'], 'estimated'),
    humidityPct: readMeasured(record['humidity']),
    preferredSetpointC: readMeasured(record['preferred_setpoint_c'], 'estimated'),
    pending: readAcPending(record['pending']),
  };
}

export function readRooms(value: unknown): RoomView[] {
  return asArray(value)
    .map((raw): RoomView => {
      const record = asRecord(raw);
      const room = asString(record['room']);
      const ac = record['ac'];
      return {
        room,
        state: readRoomState(record['state']),
        switches: asArray(record['switches']).map(readSwitch),
        holds: asArray(record['holds']).map(readHold),
        ac: ac === null || ac === undefined ? null : readAc(asString(asRecord(ac)['unit'], room), ac),
        temperatureC: record['temperature_c'] === undefined ? null : readMeasured(record['temperature_c']),
        humidityPct: record['humidity_pct'] === undefined ? null : readMeasured(record['humidity_pct']),
      };
    })
    .sort((a, b) => a.room.localeCompare(b.room));
}

function readSuggestionPattern(value: unknown): SuggestionPatternView | null {
  const record = asRecord(value);
  if (Object.keys(record).length === 0) {
    return null;
  }
  return {
    load: asString(record['load']),
    kind: asString(record['kind']),
    room: asString(record['room']),
    daysSeen: asNumber(record['days_seen'], 0),
    windowDays: asNumber(record['window_days'], 0),
    observations: asNumber(record['observations'], 0),
    confidence: asNumber(record['confidence'], 0),
  };
}

export function readSuggestions(value: unknown): SuggestionView[] {
  const record = asRecord(value);
  const raw = Array.isArray(value) ? value : asArray(record['suggestions']);
  return raw.map((item): SuggestionView => {
    const suggestion = asRecord(item);
    return {
      id: asString(suggestion['id']),
      at: asNullableString(suggestion['at']),
      evidence: asString(suggestion['evidence']),
      title: asString(suggestion['title']),
      explanation: asString(suggestion['explanation']),
      confidence: asNumber(suggestion['confidence'], 0),
      rule: asString(suggestion['rule']),
      pattern: readSuggestionPattern(suggestion['pattern']),
    };
  });
}

// -------------------------------------------------------------------- health

function readDeviation(value: unknown): DeviationView {
  const record = asRecord(value);
  return {
    metric: asString(record['metric']),
    judged: asBoolean(record['judged'], false),
    flagged: asBoolean(record['flagged'], false),
    observed: asNullableNumber(record['observed']),
    expected: asNullableNumber(record['expected']),
    deviationPct: asNullableNumber(record['deviation_pct']),
    unit: asNullableString(record['unit']),
    normalised: asBoolean(record['normalised_for_temperature'], false),
    ambientC: asNullableNumber(record['ambient_c']),
    samples: asNumber(record['samples'], 0),
    shape: readShape(record['shape']),
    // Vitals states this itself, and it is always ESTIMATED: a mean over a
    // window compared against a fitted line is not a measurement.
    confidence: readConfidence(record['confidence'] ?? 'estimated'),
    reason: asString(record['reason']),
  };
}

export function readHealth(value: unknown): HealthView {
  const record = asRecord(value);
  const appliances: ApplianceView[] = Object.entries(asRecord(record['appliances']))
    .map(([name, raw]): ApplianceView => {
      const appliance = asRecord(raw);
      const judgement = asRecord(appliance['judgement']);
      return {
        name,
        label: asString(appliance['label'], name),
        room: asNullableString(appliance['room']),
        cyclesHeld: asNumber(appliance['cycles_held'], 0),
        cyclesDropped: asNumber(appliance['cycles_dropped'], 0),
        ambientC: asNullableNumber(appliance['ambient_c']),
        temperatureSensitive: asBoolean(appliance['temperature_sensitive'], false),
        judged: asBoolean(judgement['judged'], false),
        reason: asString(judgement['reason']),
        deviations: asArray(judgement['deviations']).map(readDeviation),
      };
    })
    .sort((a, b) => a.label.localeCompare(b.label));
  const dismissed: Record<string, string> = {};
  for (const [key, reason] of Object.entries(asRecord(record['dismissed']))) {
    dismissed[key] = asString(reason);
  }
  return {
    at: asNullableString(record['at']),
    thresholdPct: asNumber(record['threshold_pct'], 20),
    baselineWindowDays: asNumber(record['baseline_window_days'], 0),
    recentWindowDays: asNumber(record['recent_window_days'], 0),
    confidence: readConfidence(record['confidence'] ?? 'estimated'),
    disclosure: asString(record['disclosure']),
    appliances,
    dismissed,
  };
}

// ------------------------------------------------------------------ guardian

function readDryCycle(value: unknown, running: readonly string[]): DryCycleView {
  const record = asRecord(value);
  const room = asString(record['room']);
  return {
    room,
    unit: asNullableString(record['unit']),
    startedAt: asNullableString(record['started_at']),
    endedAt: asNullableString(record['ended_at']),
    startRh: asNullableNumber(record['start_rh']),
    endRh: asNullableNumber(record['end_rh']),
    durationS: asNullableNumber(record['duration_s']),
    why: asString(record['why']),
    running: running.includes(room) && asNullableString(record['ended_at']) === null,
  };
}

function readLeak(value: unknown): LeakView {
  const record = asRecord(value);
  return {
    at: asNullableString(record['at']),
    sensor: asString(record['sensor']),
    room: asNullableString(record['room']),
    mainShut: asBoolean(record['main_shut'], false),
  };
}

function readPhoto(value: unknown): PhotoView {
  if (typeof value === 'string') {
    // A bare path carries no time. It is shown without one rather than with
    // the time it happened to be read, which would be a fabricated timestamp
    // on evidence about who was in somebody's house.
    return { ref: value, at: null };
  }
  const record = asRecord(value);
  return { ref: asString(record['ref'], asString(record['uri'])), at: asNullableString(record['at']) };
}

function readVisit(value: unknown): VisitView {
  const record = asRecord(value);
  return {
    who: asString(record['who']),
    startedAt: asNullableString(record['started_at']),
    endedAt: asNullableString(record['ended_at']),
    durationS: asNullableNumber(record['duration_s']),
    bodiesSeen: asNumber(record['bodies_seen'], 0),
    corroborated: asBoolean(record['corroborated'], false),
    photos: asArray(record['photos']).map(readPhoto),
    closedBy: asString(record['closed_by']),
  };
}

function readSimulationSlot(value: unknown): SimulationSlotView {
  if (Array.isArray(value)) {
    return { opens: asString(value[0]), closes: asString(value[1]) };
  }
  const record = asRecord(value);
  return { opens: asString(record['opens']), closes: asString(record['closes']) };
}

export function readGuardian(value: unknown): GuardianView {
  const record = asRecord(value);
  const drying = asArray(record['drying']).map((item) => asString(item));
  const simulated: SimulationChannelView[] = Object.entries(asRecord(record['simulated']))
    .map(([target, raw]) => {
      const channel = asRecord(raw);
      return {
        target,
        on: asTriState(channel['on']),
        slots: asNumber(channel['slots'], 0),
        plan: asArray(channel['plan']).map(readSimulationSlot),
      };
    })
    .sort((a, b) => a.target.localeCompare(b.target));
  const humidity: RoomHumidityView[] = Object.entries(asRecord(record['humidity']))
    .map(([room, raw]) => ({ room, humidity: readMeasured(raw) }))
    .sort((a, b) => a.room.localeCompare(b.room));
  return {
    mode: readHouseMode(record['mode']),
    active: asBoolean(record['active'], false),
    mainShut: asBoolean(record['main_shut'], false),
    mainValveEntity: asNullableString(record['main_valve_entity']),
    valveOpenState: asBoolean(record['valve_open_state'], true),
    drying,
    dryCycles: asArray(record['dry_cycles']).map((item) => readDryCycle(item, drying)),
    leaks: asArray(record['leaks']).map(readLeak),
    visits: asArray(record['visits']).map(readVisit),
    openVisit: record['open_visit'] === null || record['open_visit'] === undefined
      ? null
      : readVisit(record['open_visit']),
    simulated,
    humidity,
  };
}

// --------------------------------------------------------------------- shell

/** Read one `GET /app/shell` document. Missing sections come back empty. */
export function parseShellData(body: unknown, alerts: readonly Alert[] = []): ShellData {
  const record = asRecord(body);
  const tariff = readTariff(record['tariff']);
  return {
    at: asNullableString(record['at']),
    site: asString(record['site']),
    house: readHouse(record['house']),
    // The crossing figures live in the slab warning today. Preferring the
    // snapshot when it has them means the hub can start sending them without
    // an app release.
    tariff: tariff.crossing === null ? { ...tariff, crossing: crossingFromAlerts(alerts) } : tariff,
    energy: readEnergy(record['energy']),
    rooms: readRooms(record['rooms']),
    suggestions: readSuggestions(record['suggestions']),
    health: readHealth(record['health']),
    guardian: readGuardian(record['guardian']),
    alerts,
  };
}

/** An empty document, for the first frame before anything has arrived. */
export function emptyShellData(): ShellData {
  return parseShellData({}, []);
}
