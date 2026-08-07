/**
 * Health: what the month cost, and which appliance is drifting.
 *
 * WHY EVERY FIGURE ON THIS SCREEN IS AN ESTIMATE
 * ----------------------------------------------
 * `VitalsModule` compares a mean over a window of measured cycles against a
 * line fitted to that appliance's own history at the temperature it was working
 * at. That is a good way to find a failing door seal and it is not a
 * measurement, so the hub labels the whole report ESTIMATED and this screen
 * carries the label through to every number on it. A fridge "using 23 % more"
 * is a claim with a confidence interval hiding behind it, and presenting it as
 * a fact is how a customer ends up buying a compressor they did not need.
 *
 * NORMALISED FOR WEATHER, AND IT SAYS SO
 * --------------------------------------
 * A heat wave is a step change in a fridge's duty cycle. A comparison that had
 * not removed the weather first would call every April a fault, and by the
 * third April nobody would read the screen. Each deviation states the ambient
 * temperature it was normalised at -- and states it when it was *not*
 * normalised, because "not corrected for the weather" is the more important of
 * the two sentences.
 *
 * DISMISSING TAKES A REASON
 * -------------------------
 * A swipe-away teaches the hub nothing and the same finding comes back next
 * week. A reason -- "we changed something", "already dealt with", "this reading
 * looks wrong" -- is the only input that lets it stop being wrong in the same
 * way twice, so the dialogue has no bare "dismiss" button in it.
 */

import { getLocale, type Locale } from '../../i18n';
import { st } from '../../components/i18n';
import {
  amount,
  connectionBanner,
  control,
  money,
  qualify,
  type ScreenInput,
} from '../shell/present';
import { omissionsFor } from '../energy/model';
import type { ApplianceView, ControlView, DeviationView, ValueView } from '../shell/types';

/** The slider's range. Below 5 % everything is a finding; above 60 % nothing is. */
export const THRESHOLD_MIN_PCT = 5;
export const THRESHOLD_MAX_PCT = 60;
export const THRESHOLD_STEP_PCT = 5;

/** Why somebody is dismissing a finding. Order is the order on screen. */
export const DISMISS_REASONS = ['expected', 'fixed', 'wrong', 'notNow'] as const;
export type DismissReason = (typeof DISMISS_REASONS)[number];

export interface DismissOptionView {
  readonly reason: DismissReason;
  readonly control: ControlView;
}

export interface DeviationRowView {
  readonly metric: string;
  readonly headline: string;
  readonly shapeText: string;
  readonly weatherText: string;
  readonly observed: ValueView;
  readonly expected: ValueView;
  readonly flagged: boolean;
  readonly dismissed: boolean;
  readonly dismissTitle: string;
  readonly dismissExplain: string;
  readonly dismissLabel: string;
  readonly dismissOptions: readonly DismissOptionView[];
}

export interface ApplianceCardView {
  readonly name: string;
  readonly label: string;
  readonly room: string | null;
  readonly cyclesLabel: string;
  readonly notWatchedText: string | null;
  readonly deviations: readonly DeviationRowView[];
}

export interface ThresholdView {
  readonly title: string;
  readonly valueLabel: string;
  readonly explain: string;
  readonly value: number;
  readonly min: number;
  readonly max: number;
  readonly step: number;
  readonly enabled: boolean;
  readonly disabledReason: string | null;
}

export interface HealthModel {
  readonly title: string;
  readonly banner: ReturnType<typeof connectionBanner>;
  readonly monthly: {
    readonly title: string;
    readonly unitsLabel: string;
    readonly chargeLabel: string;
    readonly charge: ValueView;
    readonly previousLabel: string;
    readonly omissions: { readonly text: string; readonly why: string } | null;
  };
  readonly appliancesTitle: string;
  readonly appliances: readonly ApplianceCardView[];
  readonly appliancesEmptyText: string;
  /** The hub's own sentence about why nothing here is a measurement. */
  readonly disclosure: string;
  readonly threshold: ThresholdView;
}

export function buildHealthModel(input: ScreenInput): HealthModel {
  const locale = input.locale ?? getLocale();
  const options = { locale };
  const { tariff, health } = input.data;
  const bill = tariff.billSoFar;
  const previous = tariff.history.length > 0 ? tariff.history[tariff.history.length - 1] : undefined;

  return {
    title: st('health.title', undefined, options),
    banner: connectionBanner(input.status, options),
    monthly: {
      title: st('health.monthly.title', undefined, options),
      unitsLabel: st(
        'health.monthly.units',
        { units: amount(tariff.unitsSoFar, 'measured', { ...options, decimals: 1 }).text },
        options,
      ),
      chargeLabel: st(
        'health.monthly.charge',
        {
          rupees: money(bill === null ? null : bill.energyCharge, bill?.confidence ?? 'unknown', options)
            .text,
        },
        options,
      ),
      charge: money(bill === null ? null : bill.energyCharge, bill?.confidence ?? 'unknown', options),
      previousLabel:
        previous === undefined
          ? st('health.monthly.noHistory', undefined, options)
          : st(
              'health.monthly.previous',
              {
                units: amount(previous.units, 'measured', { ...options, decimals: 1 }).text,
                rupees: money(
                  previous.bill === null ? null : previous.bill.energyCharge,
                  previous.bill?.confidence ?? 'unknown',
                  options,
                ).text,
              },
              options,
            ),
      omissions: omissionsFor(bill, locale),
    },
    appliancesTitle: st('health.appliances.title', undefined, options),
    appliances: health.appliances.map((appliance) => applianceCard(appliance, input)),
    appliancesEmptyText: st('health.appliances.empty', undefined, options),
    disclosure: health.disclosure,
    threshold: {
      title: st('health.threshold.title', undefined, options),
      valueLabel: st(
        'health.threshold.value',
        { percent: amount(health.thresholdPct, 'measured', options).text },
        options,
      ),
      explain: st('health.threshold.explain', undefined, options),
      value: health.thresholdPct,
      min: THRESHOLD_MIN_PCT,
      max: THRESHOLD_MAX_PCT,
      step: THRESHOLD_STEP_PCT,
      enabled: input.status.canControl,
      disabledReason: input.status.canControl ? null : st('control.disabled', undefined, options),
    },
  };
}

/**
 * The control that writes a new threshold.
 *
 * A function rather than a field because a slider produces a value the model
 * did not know about when it was built. It is still a {@link ControlView}, so
 * it is still disabled offline -- a slider that slid while the house was
 * unreachable and silently did nothing is worse than one that will not move.
 */
export function thresholdControl(input: ScreenInput, percent: number): ControlView {
  const clamped = Math.min(
    THRESHOLD_MAX_PCT,
    Math.max(THRESHOLD_MIN_PCT, Math.round(percent / THRESHOLD_STEP_PCT) * THRESHOLD_STEP_PCT),
  );
  return control({
    id: 'health.threshold',
    labelKey: 'health.threshold.value',
    labelParams: { percent: clamped },
    status: input.status,
    command: { kind: 'post', path: '/health/threshold', body: { threshold_pct: clamped } },
    locale: input.locale ?? getLocale(),
  });
}

function applianceCard(appliance: ApplianceView, input: ScreenInput): ApplianceCardView {
  const locale = input.locale ?? getLocale();
  const options = { locale };
  return {
    name: appliance.name,
    label: appliance.label,
    room: appliance.room,
    cyclesLabel: st('health.trend.cycles', { count: appliance.cyclesHeld }, options),
    // "Nothing wrong" and "not watching" look identical on a screen and are not
    // the same thing at all, so the second one says so, with the hub's reason.
    notWatchedText: appliance.judged
      ? null
      : st('health.trend.notJudged', { reason: appliance.reason }, options),
    deviations: appliance.deviations.map((deviation) =>
      deviationRow(appliance, deviation, input, locale),
    ),
  };
}

function deviationRow(
  appliance: ApplianceView,
  deviation: DeviationView,
  input: ScreenInput,
  locale: Locale,
): DeviationRowView {
  const options = { locale };
  const pct = deviation.deviationPct;
  // The qualifier goes on the whole sentence rather than on the number inside
  // it: "23.5 (estimated)% above its own baseline" is unreadable, and an
  // unqualified "23.5%" inside a sentence nobody marked would be the failure
  // this rule exists to stop. One estimate, one label, at the end of the claim.
  const headline =
    pct === null || Math.abs(pct) < 0.05
      ? st('health.trend.steady', undefined, options)
      : qualify(
          st(
            pct > 0 ? 'health.trend.higher' : 'health.trend.lower',
            { percent: amount(Math.abs(pct), 'measured', { ...options, decimals: 1 }).text },
            options,
          ),
          'estimated',
          locale,
        );
  const shapeKey = `health.trend.shape.${deviation.shape}`;
  const weatherText =
    deviation.normalised && deviation.ambientC !== null
      ? st(
          'health.trend.normalised',
          {
            value: amount(deviation.ambientC, 'measured', { ...options, decimals: 1 }).text,
          },
          options,
        )
      : st('health.trend.notNormalised', undefined, options);
  const dismissKey = `${appliance.name}:${deviation.metric}`;
  return {
    metric: deviation.metric,
    headline,
    shapeText: st(shapeKey, undefined, options),
    weatherText,
    // Both figures come from the vitals report, which is ESTIMATED throughout;
    // `deviation.confidence` carries that and the presenter prints it.
    observed: amount(deviation.observed, deviation.confidence, { ...options, decimals: 2 }),
    expected: amount(deviation.expected, deviation.confidence, { ...options, decimals: 2 }),
    flagged: deviation.flagged,
    dismissed: Object.prototype.hasOwnProperty.call(input.data.health.dismissed, dismissKey),
    dismissTitle: st('health.dismiss.title', undefined, options),
    dismissExplain: st('health.dismiss.explain', undefined, options),
    dismissLabel: st('health.dismiss', undefined, options),
    dismissOptions: DISMISS_REASONS.map((reason) => ({
      reason,
      control: control({
        id: `health.dismiss:${dismissKey}:${reason}`,
        labelKey: `health.dismiss.reason.${reason}`,
        status: input.status,
        command: {
          kind: 'post',
          path: `/health/${encodeURIComponent(appliance.name)}/dismiss`,
          body: { metric: deviation.metric, reason },
        },
        locale,
      }),
    })),
  };
}
