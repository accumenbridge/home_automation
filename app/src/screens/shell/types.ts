/**
 * What the five screens read. **The app's shapes, not the hub's JSON.**
 *
 * Same discipline as `src/api/types.ts`, one level up: the hub publishes
 * snake_case dictionaries out of `TariffModule.snapshot()`,
 * `EnergyModule.snapshot()`, `VitalsModule.report()`,
 * `GuardianModule.snapshot()`, `HouseState.snapshot()` and
 * `SuggestModule.snapshot()`, and `parse.ts` translates every one of them
 * exactly once so that a rename on the hub is a compile error in one file.
 *
 * THE ONE TYPE THAT MATTERS MOST
 * ------------------------------
 * {@link Measured}. Every number that reaches a screen carries its
 * {@link ConfidenceLevel} beside it, because that is how it arrives from the
 * hub -- `Reading` in `hub/veyviz_agent/types.py` pairs a value with a
 * `Confidence` for exactly this reason. A screen cannot render a figure without
 * having its confidence in hand, and `present.ts` is the only place allowed to
 * turn one into text. An ESTIMATED rupee figure shown as a fact is the failure
 * that rule exists to prevent, and the type is what makes forgetting it hard.
 *
 * `value: null` is never zero and never "off". It is the hub saying it could
 * not measure, which is rule 3 in `docs/architecture.md`.
 */

import type { Alert } from '../../api/types';

/** Mirrors `Confidence` in `hub/veyviz_agent/types.py`. */
export type ConfidenceLevel = 'measured' | 'estimated' | 'unknown';

/** One number and how much it should be trusted. */
export interface Measured {
  readonly value: number | null;
  readonly confidence: ConfidenceLevel;
  /** The hub's own unit string, when it gave one. Display uses i18n units. */
  readonly unit: string | null;
}

/** House modes, mirroring `HouseMode`. */
export type HouseModeName = 'home_awake' | 'home_asleep' | 'away' | 'vacant' | 'unknown';

/** Room occupancy, mirroring `RoomState`. */
export type RoomStateName = 'empty' | 'transient' | 'occupied' | 'grace' | 'unknown';

/** Billing cycle, mirroring `CycleType`. */
export type CycleName = 'monthly' | 'bi_monthly';

// ------------------------------------------------------------------- tariff

/** One cycle's charges, with the unknown components left unknown. */
export interface BillView {
  readonly units: number;
  readonly cycle: CycleName;
  readonly telescopic: boolean;
  /** The single rate applied to every unit above the telescopic limit. */
  readonly bandRate: number | null;
  readonly energyCharge: number;
  readonly duty: number;
  readonly meterRent: number;
  /**
   * `null` because KSEB's published fixed charge could not be reconciled --
   * see `hub/veyviz_agent/tariff.py`. It is absent, not zero, and
   * {@link omissions} names it so the screen must say so.
   */
  readonly fixedCharge: number | null;
  readonly fuelSurcharge: number | null;
  readonly total: number;
  readonly complete: boolean;
  readonly omissions: readonly string[];
  readonly confidence: ConfidenceLevel;
  readonly orderRef: string;
  readonly verified: boolean;
  readonly effectiveRate: number | null;
}

/**
 * What one more unit past the next boundary costs.
 *
 * Supplied by the hub, never computed here. The slab arithmetic is
 * non-telescopic above the limit -- one rate reaching back over every unit --
 * and a second implementation of it in TypeScript would be a second answer to
 * "what will this cost", which is precisely the number that must have one.
 */
export interface CrossingView {
  readonly boundaryUnits: number;
  readonly chargeAtBoundary: number;
  readonly chargeOneOver: number;
  readonly cost: number;
  readonly bandRate: number | null;
}

export interface TariffView {
  readonly unitsSoFar: number;
  readonly projectedUnits: number | null;
  readonly lowerUnits: number | null;
  readonly upperUnits: number | null;
  readonly elapsedDays: number;
  readonly cycleDays: number;
  readonly dailyRate: number | null;
  readonly confidence: ConfidenceLevel;
  readonly cycle: CycleName;
  /** Why the projection may not be shown. Empty string when it may. */
  readonly withheldBecause: string;
  /** Every level at which the bill steps. Computed by the hub from the order. */
  readonly boundaries: readonly number[];
  /** The next cliff above the meter reading. **Not** hardcoded to 250. */
  readonly nextBoundaryUnits: number | null;
  readonly warnedBoundaries: readonly number[];
  readonly billSoFar: BillView | null;
  readonly projectedBill: BillView | null;
  readonly crossing: CrossingView | null;
  /** Units consumed today, when the hub is keeping a daily figure. */
  readonly unitsToday: number | null;
  /** Today's share of the energy charge, in rupees. */
  readonly costToday: Measured | null;
  /** Closed cycles, most recent last. */
  readonly history: readonly ClosedCycleView[];
}

export interface ClosedCycleView {
  readonly cycleStart: string | null;
  readonly cycleEnd: string | null;
  readonly units: number;
  readonly bill: BillView | null;
}

// ------------------------------------------------------------------- energy

export type SupplyMode = 'grid' | 'inverter' | 'unknown';

export interface CircuitCostView {
  readonly name: string;
  readonly kwh: number;
  readonly share: number;
  readonly rupees: number;
}

export interface ShedCandidateView {
  readonly load: string;
  readonly label: string;
  readonly room: string | null;
  readonly kind: string | null;
  readonly switchEntity: string | null;
  readonly rank: number;
  readonly watts: Measured;
  readonly minutesGained: number | null;
  readonly runtimeAfterMin: number | null;
  readonly reason: string;
  /** The hub states this in the payload rather than leaving it to be assumed. */
  readonly advisoryOnly: boolean;
}

export interface EnergyView {
  readonly mode: SupplyMode;
  readonly modeReason: string;
  /** True when every derived figure below is worked out, not measured. */
  readonly estimated: boolean;
  readonly confidence: ConfidenceLevel;
  readonly assumedVoltage: number | null;
  readonly gridVoltage: number | null;
  readonly overloaded: boolean;
  /** The hub's own sentence about why these figures are estimates. */
  readonly disclosure: string;
  readonly readings: Readonly<Record<string, Measured>>;
  readonly housePower: Measured;
  readonly batteryRuntime: Measured;
  readonly batteryFraction: Measured;
  readonly costUnits: number | null;
  readonly costEnergyCharge: number | null;
  readonly costConfidence: ConfidenceLevel;
  readonly costDisclosure: string;
  readonly circuits: readonly CircuitCostView[];
  readonly shedPlan: readonly ShedCandidateView[];
}

// -------------------------------------------------------------------- house

export interface HouseView {
  readonly mode: HouseModeName;
  readonly modeSince: string | null;
  readonly armed: boolean;
  readonly bodies: number | null;
  readonly rooms: Readonly<Record<string, RoomStateName>>;
}

// -------------------------------------------------------------------- rooms

export interface SwitchView {
  readonly key: string;
  readonly label: string;
  readonly kind: string | null;
  /** `null` means the hub could not say. It does not mean off. */
  readonly on: boolean | null;
  readonly available: boolean;
  /** Left alone by "switch everything off": a fridge, a pump, a pooja lamp. */
  readonly essential: boolean;
}

export interface HoldView {
  /** The `hold<n>` entity. Writing `false` to it is what releases the hold. */
  readonly key: string;
  readonly label: string;
  /** The relay channel this hold is guarding. */
  readonly target: string;
  readonly active: boolean;
  /**
   * When the hold releases itself, ISO-8601, or `null` when the hub did not
   * say. A device publishes the hold as a boolean and nothing else, so a
   * missing expiry is the normal case and the screen says "until someone
   * releases it" rather than inventing a countdown.
   */
  readonly until: string | null;
}

export interface AcPendingView {
  readonly sentAt: string | null;
  readonly attempts: number;
  readonly resolved: boolean;
  readonly verified: boolean;
}

export interface AcView {
  readonly unit: string;
  readonly room: string;
  readonly key: string | null;
  readonly transport: string;
  readonly power: boolean | null;
  readonly mode: string | null;
  readonly setpointC: number | null;
  readonly fan: string | null;
  readonly powerW: Measured;
  readonly indoorC: Measured;
  readonly heatIndexC: Measured;
  readonly humidityPct: Measured;
  readonly preferredSetpointC: Measured;
  readonly pending: AcPendingView | null;
}

export interface RoomView {
  readonly room: string;
  readonly state: RoomStateName;
  readonly switches: readonly SwitchView[];
  readonly holds: readonly HoldView[];
  readonly ac: AcView | null;
  readonly temperatureC: Measured | null;
  readonly humidityPct: Measured | null;
}

export interface SuggestionPatternView {
  readonly load: string;
  readonly kind: string;
  readonly room: string;
  readonly daysSeen: number;
  readonly windowDays: number;
  readonly observations: number;
  readonly confidence: number;
}

export interface SuggestionView {
  readonly id: string;
  readonly at: string | null;
  readonly evidence: string;
  readonly title: string;
  readonly explanation: string;
  readonly confidence: number;
  readonly rule: string;
  readonly pattern: SuggestionPatternView | null;
}

// ------------------------------------------------------------------- health

export type ChangeShape = 'trend' | 'step' | 'steady' | 'unknown';

export interface DeviationView {
  readonly metric: string;
  readonly judged: boolean;
  readonly flagged: boolean;
  readonly observed: number | null;
  readonly expected: number | null;
  readonly deviationPct: number | null;
  readonly unit: string | null;
  /** True when the comparison removed the weather before judging. */
  readonly normalised: boolean;
  readonly ambientC: number | null;
  readonly samples: number;
  readonly shape: ChangeShape;
  readonly confidence: ConfidenceLevel;
  readonly reason: string;
}

export interface ApplianceView {
  readonly name: string;
  readonly label: string;
  readonly room: string | null;
  readonly cyclesHeld: number;
  readonly cyclesDropped: number;
  readonly ambientC: number | null;
  readonly temperatureSensitive: boolean;
  readonly judged: boolean;
  readonly reason: string;
  readonly deviations: readonly DeviationView[];
}

export interface HealthView {
  readonly at: string | null;
  readonly thresholdPct: number;
  readonly baselineWindowDays: number;
  readonly recentWindowDays: number;
  readonly confidence: ConfidenceLevel;
  readonly disclosure: string;
  readonly appliances: readonly ApplianceView[];
  /** Dismissals this app has already sent, by `appliance:metric`. */
  readonly dismissed: Readonly<Record<string, string>>;
}

// ----------------------------------------------------------------- guardian

export interface DryCycleView {
  readonly room: string;
  readonly unit: string | null;
  readonly startedAt: string | null;
  readonly endedAt: string | null;
  readonly startRh: number | null;
  readonly endRh: number | null;
  readonly durationS: number | null;
  readonly why: string;
  readonly running: boolean;
}

export interface LeakView {
  readonly at: string | null;
  readonly sensor: string;
  readonly room: string | null;
  readonly mainShut: boolean;
}

export interface PhotoView {
  readonly ref: string;
  /** ISO-8601, or `null` when the photo carries no timestamp. */
  readonly at: string | null;
}

export interface VisitView {
  readonly who: string;
  readonly startedAt: string | null;
  readonly endedAt: string | null;
  readonly durationS: number | null;
  readonly bodiesSeen: number;
  /** A presence node agreed that somebody was there. A tap alone does not. */
  readonly corroborated: boolean;
  readonly photos: readonly PhotoView[];
  readonly closedBy: string;
}

export interface SimulationSlotView {
  readonly opens: string;
  readonly closes: string;
}

export interface SimulationChannelView {
  readonly target: string;
  readonly on: boolean | null;
  readonly slots: number;
  readonly plan: readonly SimulationSlotView[];
}

export interface GuardianView {
  readonly mode: HouseModeName;
  readonly active: boolean;
  readonly mainShut: boolean;
  /**
   * The valve's entity key, when the hub named it. `null` disables the control
   * with a stated reason -- there is no guessing at an entity key that would
   * command something else in the house.
   */
  readonly mainValveEntity: string | null;
  /** The entity value that means "open". Some valves are active-low. */
  readonly valveOpenState: boolean;
  readonly drying: readonly string[];
  readonly dryCycles: readonly DryCycleView[];
  readonly leaks: readonly LeakView[];
  readonly visits: readonly VisitView[];
  readonly openVisit: VisitView | null;
  readonly simulated: readonly SimulationChannelView[];
  readonly humidity: readonly RoomHumidityView[];
}

export interface RoomHumidityView {
  readonly room: string;
  readonly humidity: Measured;
}

// -------------------------------------------------------------------- shell

/** Everything the five screens read, in one document. */
export interface ShellData {
  readonly at: string | null;
  readonly site: string;
  readonly house: HouseView;
  readonly tariff: TariffView;
  readonly energy: EnergyView;
  readonly rooms: readonly RoomView[];
  readonly suggestions: readonly SuggestionView[];
  readonly health: HealthView;
  readonly guardian: GuardianView;
  readonly alerts: readonly Alert[];
}

// ----------------------------------------------------------------- commands

/**
 * What a control asks for, as data.
 *
 * Screens build these; `dispatch.ts` is the only thing that turns one into a
 * call on `VeyvizClient`. Keeping the intent as data is what lets the tests
 * assert what a button *would* send without a socket, and it keeps every
 * command on the one path through `ConnectionManager.command` -- see the
 * refusal in `src/api/rest.ts`.
 */
export type ShellCommand =
  | { readonly kind: 'switch'; readonly key: string; readonly on: boolean }
  | { readonly kind: 'number'; readonly key: string; readonly value: number }
  | { readonly kind: 'button'; readonly key: string }
  | {
      readonly kind: 'climate';
      readonly key: string;
      readonly power?: boolean;
      readonly mode?: string;
      readonly setpointC?: number;
      readonly fan?: string;
    }
  /**
   * A hub-side *decision*, not a control command: answering a suggestion,
   * dismissing a health finding, moving a threshold. It goes over REST because
   * it is not a light switching, and because `CommandGate`'s no-queue rule is
   * about entity commands -- a preference written to the hub genuinely should
   * be recorded rather than discarded.
   */
  | {
      readonly kind: 'post';
      readonly path: string;
      readonly body?: Readonly<Record<string, unknown>>;
    }
  | { readonly kind: 'batch'; readonly commands: readonly ShellCommand[] };

/**
 * A control, with the answer to "may this be pressed right now" already in it.
 *
 * `enabled` is false whenever a command sent now could not be delivered now.
 * The screens never compute that themselves: it comes from
 * `ConnectionStatus.canControl`, which is the single flag the connection layer
 * exists to publish.
 */
export interface ControlView {
  readonly id: string;
  readonly label: string;
  readonly enabled: boolean;
  /** Why it cannot be pressed, already translated. `null` when it can. */
  readonly disabledReason: string | null;
  readonly command: ShellCommand | null;
  /** Shown before the command is sent. `null` when no confirmation is needed. */
  readonly confirm: ConfirmView | null;
}

export interface ConfirmView {
  readonly title: string;
  readonly body: string;
  readonly confirmLabel: string;
  readonly cancelLabel: string;
}

/** A figure ready to be put on screen: text, and what it is. */
export interface ValueView {
  /** Already translated, already carrying its "(estimated)" if it needed one. */
  readonly text: string;
  readonly confidence: ConfidenceLevel;
  /** True when {@link text} carries the estimated qualifier. */
  readonly estimated: boolean;
  /** The longer explanation, for a tap. `null` when there is nothing to add. */
  readonly note: string | null;
}
