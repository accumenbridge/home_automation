/**
 * Energy: the slab gauge. **The screen the product is for.**
 *
 * A Kerala household does not overspend by leaving a light on. It overspends by
 * crossing a slab boundary in the last week of a cycle, because above the
 * telescopic limit KSEB stops billing slab by slab and charges *one rate on
 * every unit, including the first fifty*. Two hundred and fifty units cost
 * ₹1,668 of energy charge; two hundred and fifty-one cost ₹1,930. That single
 * unit costs ₹261.75, and nothing on a KSEB bill tells anybody so in advance.
 *
 * FOUR THINGS THIS FILE WILL NOT DO
 * ---------------------------------
 * 1. **It does not hardcode 250.** The boundaries come from the hub, computed
 *    from the order in force -- 250, 300, 350, 400, 500 for a monthly consumer
 *    and all of them doubled for a bi-monthly one, whose *first* cliff is
 *    therefore 500. The 500-unit edge is the steepest single unit in the whole
 *    domestic tariff, and a gauge that stopped caring after 250 would be
 *    silent exactly where the stake is highest. See `next_boundary()` in
 *    `hub/veyviz_agent/tariff.py`, which exists so that no caller may do this.
 * 2. **It does not compute the crossing cost.** That arithmetic has one
 *    implementation and it is on the hub. If neither the snapshot nor the slab
 *    warning carries the figures, the screen shows the boundary and says
 *    nothing about rupees.
 * 3. **It does not hide the missing fixed charge.** The published sources for
 *    KSEB's fixed charge contradict each other by a factor of three, so the hub
 *    leaves it out and names the omission. {@link EnergyModel.omissions} is
 *    non-null whenever the bill is partial, and the screen renders it beside
 *    the money rather than in a settings page nobody opens. A bill projection
 *    that quietly reads low is the failure the whole tariff module is shaped
 *    around.
 * 4. **It does not show a projection the hub declared unusable.** Extrapolating
 *    day seven of a sixty-day cycle multiplies the sampling error by about
 *    eight and a half. `parse.ts` drops the numbers in that case and this file
 *    shows the reason instead.
 */

import { getLocale } from '../../i18n';
import { formatMinutes, st } from '../../components/i18n';
import {
  amount,
  connectionBanner,
  control,
  money,
  quantity,
  type ScreenInput,
} from '../shell/present';
import type {
  BillView,
  CircuitCostView,
  ControlView,
  ShedCandidateView,
  ValueView,
} from '../shell/types';

/** Headroom past the next boundary, so the marker is never on the edge. */
const GAUGE_HEADROOM = 1.12;

export interface GaugeTickView {
  readonly units: number;
  /** 0..1 along the scale. The screen multiplies by its own width. */
  readonly position: number;
  readonly label: string;
  readonly crossed: boolean;
  readonly isNext: boolean;
}

export interface GaugeView {
  readonly scaleMax: number;
  readonly nowUnits: number;
  readonly nowPosition: number;
  readonly nowLabel: string;
  /** `null` when the cycle is too young to project. */
  readonly projection: {
    readonly units: number;
    readonly position: number;
    readonly lowPosition: number;
    readonly highPosition: number;
    readonly label: string;
    readonly rangeLabel: string;
  } | null;
  readonly ticks: readonly GaugeTickView[];
}

export interface CrossingBlockView {
  readonly boundaryUnits: number;
  readonly willCross: boolean;
  readonly headline: string;
  readonly cost: ValueView;
  readonly explanation: string;
  readonly rateLine: string | null;
}

export interface CircuitRowView {
  readonly name: string;
  readonly rank: number;
  readonly share: number;
  readonly shareLabel: string;
  readonly cost: ValueView;
  readonly energy: ValueView;
}

export interface ShedRowView {
  readonly rank: number;
  readonly label: string;
  readonly room: string | null;
  readonly watts: ValueView;
  readonly gainLabel: string | null;
  readonly afterLabel: string | null;
  readonly reason: string;
  readonly control: ControlView;
}

export interface InverterBlockView {
  readonly title: string;
  readonly reason: string;
  readonly runtimeLabel: string;
  readonly runtimeIsEstimate: boolean;
  readonly overloadedText: string | null;
  readonly disclosure: string;
  readonly shedTitle: string;
  readonly shed: readonly ShedRowView[];
  readonly shedEmptyText: string;
  readonly advisoryText: string;
}

export interface EnergyModel {
  readonly title: string;
  readonly banner: ReturnType<typeof connectionBanner>;
  readonly cycleLabel: string;
  readonly dayLabel: string;
  readonly unitsLabel: string;
  readonly chargeLabel: string;
  readonly charge: ValueView;
  readonly gauge: GaugeView;
  readonly projectionLines: readonly string[];
  readonly crossing: CrossingBlockView | null;
  readonly boundaryLine: string;
  /** Non-null whenever the bill leaves a component out. Never suppressed. */
  readonly omissions: { readonly text: string; readonly why: string } | null;
  readonly orderLine: string;
  readonly unverifiedLine: string | null;
  readonly circuitsTitle: string;
  readonly circuits: readonly CircuitRowView[];
  readonly circuitsEmptyText: string;
  readonly circuitsNote: string;
  readonly inverter: InverterBlockView | null;
}

export function buildEnergyModel(input: ScreenInput): EnergyModel {
  const locale = input.locale ?? getLocale();
  const options = { locale };
  const { tariff, energy } = input.data;
  const bill = tariff.billSoFar;

  return {
    title: st('energy.title', undefined, options),
    banner: connectionBanner(input.status, options),
    cycleLabel: st(
      tariff.cycle === 'bi_monthly' ? 'energy.cycle.biMonthly' : 'energy.cycle.monthly',
      undefined,
      options,
    ),
    dayLabel: st(
      'energy.cycle.day',
      { day: Math.max(1, Math.round(tariff.elapsedDays)), days: Math.round(tariff.cycleDays) },
      options,
    ),
    unitsLabel: st(
      'energy.cycle.units',
      { units: amount(tariff.unitsSoFar, 'measured', { ...options, decimals: 1 }).text },
      options,
    ),
    chargeLabel: st('energy.charge.soFar', undefined, options),
    charge: money(bill === null ? null : bill.energyCharge, bill?.confidence ?? 'unknown', options),
    gauge: buildGauge(input),
    projectionLines: projectionLines(input),
    crossing: crossingBlock(input),
    boundaryLine:
      tariff.nextBoundaryUnits === null
        ? st('energy.boundary.none', undefined, options)
        : st('energy.boundary.next', { units: tariff.nextBoundaryUnits }, options),
    omissions: omissionsFor(bill, locale),
    orderLine: st('energy.order', { ref: bill?.orderRef ?? st('state.unknown', undefined, options) }, options),
    unverifiedLine:
      bill !== null && !bill.verified ? st('energy.order.unverified', undefined, options) : null,
    circuitsTitle: st('energy.circuits', undefined, options),
    circuits: circuitRows(input),
    circuitsEmptyText: st('energy.circuits.empty', undefined, options),
    circuitsNote: st('energy.circuits.proportional', undefined, options),
    inverter: energy.mode === 'inverter' ? inverterBlock(input) : null,
  };
}

/**
 * Where the markers sit.
 *
 * The scale runs to a little past whichever is furthest: the next boundary, the
 * top of the projection interval, or the meter itself. A gauge whose needle is
 * pinned at the right-hand edge tells a household that has already crossed
 * nothing at all about how far past they are.
 */
export function buildGauge(input: ScreenInput): GaugeView {
  const locale = input.locale ?? getLocale();
  const options = { locale };
  const { tariff } = input.data;
  const candidates = [
    tariff.unitsSoFar,
    tariff.nextBoundaryUnits ?? 0,
    tariff.upperUnits ?? 0,
    tariff.projectedUnits ?? 0,
  ];
  const top = Math.max(...candidates, 1);
  const scaleMax = Math.max(top * GAUGE_HEADROOM, 1);
  const at = (units: number): number => Math.min(1, Math.max(0, units / scaleMax));

  const ticks = tariff.boundaries
    .filter((units) => units <= scaleMax)
    .map((units): GaugeTickView => ({
      units,
      position: at(units),
      label: amount(units, 'measured', options).text,
      crossed: tariff.unitsSoFar > units,
      isNext: tariff.nextBoundaryUnits === units,
    }));

  const projected = tariff.projectedUnits;
  return {
    scaleMax,
    nowUnits: tariff.unitsSoFar,
    nowPosition: at(tariff.unitsSoFar),
    nowLabel: amount(tariff.unitsSoFar, 'measured', { ...options, decimals: 1 }).text,
    projection:
      projected === null
        ? null
        : {
            units: projected,
            position: at(projected),
            lowPosition: at(tariff.lowerUnits ?? projected),
            highPosition: at(tariff.upperUnits ?? projected),
            // The projection is an extrapolation, so its label says so.
            label: amount(projected, 'estimated', options).text,
            rangeLabel: st(
              'energy.projection.range',
              {
                low: amount(tariff.lowerUnits, 'measured', options).text,
                high: amount(tariff.upperUnits, 'measured', options).text,
              },
              options,
            ),
          },
    ticks,
  };
}

function projectionLines(input: ScreenInput): string[] {
  const locale = input.locale ?? getLocale();
  const options = { locale };
  const { tariff } = input.data;
  if (tariff.projectedUnits === null) {
    const lines = [st('energy.projection.withheld', undefined, options)];
    if (tariff.withheldBecause.length > 0) {
      lines.push(st('energy.projection.withheld.why', { reason: tariff.withheldBecause }, options));
    }
    return lines;
  }
  const lines = [
    st(
      'energy.projection',
      { units: amount(tariff.projectedUnits, 'estimated', options).text },
      options,
    ),
    st(
      'energy.projection.range',
      {
        low: amount(tariff.lowerUnits, 'measured', options).text,
        high: amount(tariff.upperUnits, 'measured', options).text,
      },
      options,
    ),
  ];
  const projectedBill = tariff.projectedBill;
  if (projectedBill !== null) {
    lines.push(
      st(
        'energy.projection.bill',
        // A projected bill is an estimate twice over -- an extrapolated meter
        // reading through a partial tariff -- and is labelled once, clearly.
        { rupees: money(projectedBill.energyCharge, 'estimated', options).text },
        options,
      ),
    );
  }
  if (tariff.nextBoundaryUnits !== null) {
    const remaining = tariff.nextBoundaryUnits - tariff.unitsSoFar;
    if (remaining > 0) {
      lines.push(
        st('energy.boundary.remaining', { units: amount(remaining, 'measured', options).text }, options),
      );
    }
  }
  return lines;
}

/**
 * The rupee difference crossing makes.
 *
 * `willCross` is the hub's judgement, not a comparison of two numbers here: the
 * hub warns only when the *lower* bound of the projection interval clears the
 * boundary, so a household that merely started the month hot is not told they
 * are about to be billed differently.
 */
export function crossingBlock(input: ScreenInput): CrossingBlockView | null {
  const locale = input.locale ?? getLocale();
  const options = { locale };
  const { tariff } = input.data;
  const crossing = tariff.crossing;
  if (crossing === null) {
    return null;
  }
  const boundary = crossing.boundaryUnits;
  const willCross =
    tariff.warnedBoundaries.includes(boundary) ||
    (tariff.lowerUnits !== null && tariff.lowerUnits > boundary);
  return {
    boundaryUnits: boundary,
    willCross,
    headline: st(
      willCross ? 'energy.crossing.willCross' : 'energy.crossing.willNotCross',
      { units: boundary },
      options,
    ),
    // Energy charge only, which is what the hub computes and says: the duty
    // base is unresolved and the fixed charge is unknown, so this is the
    // largest figure that can be quoted without attaching a guess to it.
    cost: money(crossing.cost, 'estimated', options),
    explanation: st(
      'energy.crossing.explain',
      {
        units: boundary,
        before: money(crossing.chargeAtBoundary, 'measured', options).text,
        after: money(crossing.chargeOneOver, 'measured', options).text,
      },
      options,
    ),
    rateLine:
      crossing.bandRate === null
        ? null
        : st(
            'energy.crossing.rate',
            { rupees: money(crossing.bandRate, 'measured', options).text, units: boundary + 1 },
            options,
          ),
  };
}

/**
 * The disclosure. Returns `null` only when the bill is genuinely complete.
 *
 * There is deliberately no way for a caller to suppress this.
 */
export function omissionsFor(
  bill: BillView | null,
  locale = getLocale(),
): { text: string; why: string } | null {
  if (bill === null || bill.omissions.length === 0) {
    return null;
  }
  const options = { locale };
  const items = bill.omissions
    .map((item) => st(`energy.omission.${item}`, undefined, options))
    .join(', ');
  return {
    text: st('energy.omissions', { items }, options),
    why: st('energy.omissions.why', undefined, options),
  };
}

function circuitRows(input: ScreenInput): CircuitRowView[] {
  const locale = input.locale ?? getLocale();
  const options = { locale };
  const { energy } = input.data;
  // The attribution is proportional and the hub says so; the ranking is by
  // rupees because that is the question being asked of the screen.
  const sorted: CircuitCostView[] = [...energy.circuits].sort(
    (a, b) => b.rupees - a.rupees || a.name.localeCompare(b.name),
  );
  return sorted.map((circuit, index) => ({
    name: circuit.name,
    rank: index + 1,
    share: circuit.share,
    shareLabel: st(
      'value.share',
      { percent: amount(circuit.share * 100, 'measured', options).text },
      options,
    ),
    cost: money(circuit.rupees, energy.costConfidence, options),
    energy: quantity('unit.kwh', { value: circuit.kwh, confidence: energy.confidence, unit: 'kWh' }, {
      ...options,
      decimals: 1,
    }),
  }));
}

/**
 * Everything that only matters during a power cut.
 *
 * Absent entirely on mains. A permanent "battery: n/a" tile is a tile a
 * customer learns to ignore, and this one has to be read the one evening it
 * says something.
 */
function inverterBlock(input: ScreenInput): InverterBlockView {
  const locale = input.locale ?? getLocale();
  const options = { locale };
  const { energy } = input.data;
  const runtime = energy.batteryRuntime;
  return {
    title: st('energy.inverter.title', undefined, options),
    reason: st('energy.inverter.reason', { reason: energy.modeReason }, options),
    runtimeLabel:
      runtime.value === null
        ? st('energy.inverter.runtime.unknown', undefined, options)
        : st('energy.inverter.runtime', { minutes: formatMinutes(runtime.value, locale) }, options),
    // Every input to it is an assumption: the battery's size from the survey,
    // its charge from integrating an estimate, the load from current at an
    // assumed voltage. ESTIMATED is not a formality here.
    runtimeIsEstimate: runtime.confidence === 'estimated',
    overloadedText: energy.overloaded ? st('energy.inverter.overloaded', undefined, options) : null,
    disclosure: energy.disclosure,
    shedTitle: st('energy.shed.title', undefined, options),
    shed: energy.shedPlan.map((candidate) => shedRow(candidate, input)),
    shedEmptyText: st('energy.shed.empty', undefined, options),
    advisoryText: st('energy.shed.advisory', undefined, options),
  };
}

function shedRow(candidate: ShedCandidateView, input: ScreenInput): ShedRowView {
  const locale = input.locale ?? getLocale();
  const options = { locale };
  return {
    rank: candidate.rank,
    label: candidate.label,
    room: candidate.room,
    watts: quantity('unit.watts', candidate.watts, options),
    gainLabel:
      candidate.minutesGained === null
        ? null
        : st('energy.shed.gain', { minutes: formatMinutes(candidate.minutesGained, locale) }, options),
    afterLabel:
      candidate.runtimeAfterMin === null
        ? null
        : st('energy.shed.after', { minutes: formatMinutes(candidate.runtimeAfterMin, locale) }, options),
    reason: candidate.reason,
    control: control({
      id: `energy.shed:${candidate.load}`,
      labelKey: 'state.off',
      status: input.status,
      command:
        candidate.switchEntity === null
          ? null
          : { kind: 'switch', key: candidate.switchEntity, on: false },
      ...(candidate.switchEntity === null ? { unavailableKey: 'error.no-such-entity' } : {}),
      locale,
    }),
  };
}
