/**
 * The survey sheet, as a form.
 *
 * This is the digital version of `docs/install-survey.md`, and the two rules it
 * inherits from the paper are visible on every field:
 *
 * * A field may be answered, or explicitly marked **UNKNOWN with a reason**.
 *   It may not be left blank, because a blank reads as "no" to whoever prices
 *   the job. Every field therefore carries a "Cannot answer" action next to it.
 * * A measurement that crosses a stated threshold becomes a **finding**
 *   immediately, in front of the surveyor, while they are still standing next
 *   to the thing. `validate.ts` does the deducing; this screen shows it the
 *   moment the number is typed, which is the only time it can still be
 *   photographed.
 *
 * The derived bill of materials is shown at the bottom, live, so that a
 * surveyor can see the consequence of what they just typed — an antenna kit
 * appearing when they tick "metal DB" teaches the rule better than any
 * training slide.
 */

import React, { useMemo, useState } from 'react';
import { StyleSheet, Text, View } from 'react-native';

import { bomGaps, deriveBom } from '../bom';
import { validate } from '../validate';
import { patchSection, type SectionKey } from '../survey';
import { palette } from '../ui';
import type { Survey } from '../types';
import { BigButton, Card, Choice, Field, Notice, Screen, SectionTitle } from './components';

export interface SurveyScreenProps {
  readonly survey: Survey;
  readonly now: number;
  readonly onChange: (mutate: (survey: Survey) => Survey) => Promise<void>;
  readonly onMarkUnknown: (field: string, why: string) => Promise<void>;
}

type Tab = 'header' | 'supply' | 'db' | 'inverter' | 'water' | 'network' | 'findings' | 'bom';

const TABS: readonly { key: Tab; label: string }[] = [
  { key: 'header', label: '§0 Job' },
  { key: 'supply', label: '§1 Supply' },
  { key: 'db', label: '§2 Board' },
  { key: 'inverter', label: '§4 Inverter' },
  { key: 'water', label: '§6 Water' },
  { key: 'network', label: '§7 Network' },
  { key: 'findings', label: '§16 Findings' },
  { key: 'bom', label: '§17 BOM' },
];

export function SurveyScreen(props: SurveyScreenProps): React.ReactElement {
  const [tab, setTab] = useState<Tab>('header');
  const [unknownField, setUnknownField] = useState<string | null>(null);
  const [why, setWhy] = useState('');

  const validation = useMemo(
    () => validate(props.survey, props.now),
    [props.survey, props.now],
  );
  const bom = useMemo(() => deriveBom(props.survey), [props.survey]);
  const gaps = useMemo(() => bomGaps(props.survey), [props.survey]);

  const set = <K extends SectionKey>(section: K, change: Partial<Survey[K]>): void => {
    void props.onChange((survey) => patchSection(survey, section, change, props.now));
  };

  const numberField = (
    label: string,
    section: SectionKey,
    key: string,
    value: number | null,
    hint?: string,
  ): React.ReactElement => (
    <View>
      <Field
        label={label}
        value={value === null ? '' : String(value)}
        keyboardNumeric
        onChange={(text) => {
          const parsed = text.trim().length === 0 ? null : Number(text);
          set(section, {
            [key]: parsed === null || Number.isNaN(parsed) ? null : parsed,
          } as never);
        }}
        {...(hint === undefined ? {} : { hint })}
      />
      <Text
        accessibilityRole="button"
        style={styles.unknown}
        onPress={() => {
          setUnknownField(`${section}.${key}`);
          setWhy('');
        }}
      >
        {props.survey.unknowns.some((note) => note.field === `${section}.${key}`)
          ? `Marked UNKNOWN: ${props.survey.unknowns.find((note) => note.field === `${section}.${key}`)?.why}`
          : 'Cannot answer this — mark it UNKNOWN'}
      </Text>
    </View>
  );

  return (
    <Screen title="Site survey" step={`JOB ${props.survey.jobId}`}>
      <View style={styles.tabs}>
        {TABS.map((entry) => (
          <Text
            key={entry.key}
            accessibilityRole="button"
            accessibilityState={{ selected: tab === entry.key }}
            style={[styles.tab, tab === entry.key ? styles.tabActive : null]}
            onPress={() => setTab(entry.key)}
          >
            {entry.label}
          </Text>
        ))}
      </View>

      {unknownField !== null ? (
        <Card>
          <Field
            label={`Why can ${unknownField} not be answered?`}
            value={why}
            onChange={setWhy}
            placeholder="e.g. the inverter cupboard is locked and the key is with the owner"
            hint="The sheet forbids a bare blank: a blank reads as 'no' to whoever prices the job."
          />
          <BigButton
            label="Mark UNKNOWN"
            disabled={why.trim().length === 0}
            onPress={() => {
              void props.onMarkUnknown(unknownField, why.trim());
              setUnknownField(null);
            }}
          />
        </Card>
      ) : null}

      {tab === 'header' ? (
        <View>
          <Field
            label="Customer name"
            value={props.survey.header.customerName ?? ''}
            onChange={(text) => set('header', { customerName: text.length === 0 ? null : text })}
          />
          <Field
            label="Site address"
            value={props.survey.header.siteAddress ?? ''}
            onChange={(text) => set('header', { siteAddress: text.length === 0 ? null : text })}
          />
          <Field
            label="Surveyor"
            value={props.survey.header.surveyorName ?? ''}
            onChange={(text) => set('header', { surveyorName: text.length === 0 ? null : text })}
          />
          <Choice
            label="Handover language"
            options={[
              { key: 'ml', label: 'Malayalam' },
              { key: 'en', label: 'English' },
              { key: 'hi', label: 'Hindi' },
              { key: 'ta', label: 'Tamil' },
            ]}
            value={props.survey.header.language}
            onChange={(key) => set('header', { language: key as never })}
          />
          <Choice
            label="Occupancy"
            options={[
              { key: 'full_time', label: 'Full time' },
              { key: 'weekends', label: 'Weekends' },
              { key: 'vacant_caretaker', label: 'Vacant, caretaker' },
              { key: 'tenanted', label: 'Tenanted' },
            ]}
            value={props.survey.header.occupancy}
            onChange={(key) => set('header', { occupancy: key as never })}
          />
          <Field
            label="The problem, in the customer's own words"
            value={props.survey.header.statedProblem ?? ''}
            onChange={(text) => set('header', { statedProblem: text.length === 0 ? null : text })}
            hint="Quoted back at handover. Their words, not a summary."
          />
        </View>
      ) : null}

      {tab === 'supply' ? (
        <View>
          <Choice
            label="Phase configuration"
            options={[
              { key: 'single', label: 'Single-phase 230 V' },
              { key: 'three', label: 'Three-phase 415 V' },
            ]}
            value={props.survey.supply.phaseConfig}
            onChange={(key) => set('supply', { phaseConfig: key as never })}
            hint="A DB module meters one phase, and its CTs and voltage tap must be on that same phase."
          />
          {numberField(
            'Measured L–N (V)',
            'supply',
            'measuredLineNeutralVolts',
            props.survey.supply.measuredLineNeutralVolts,
          )}
          {numberField(
            'Measured N–E (V)',
            'supply',
            'measuredNeutralEarthVolts',
            props.survey.supply.measuredNeutralEarthVolts,
            'Above 5 V is a safety finding, raised automatically: it means a poor earth or a borrowed neutral.',
          )}
        </View>
      ) : null}

      {tab === 'db' ? (
        <View>
          <Choice
            label="Enclosure material"
            options={[
              { key: 'abs', label: 'ABS / plastic' },
              { key: 'metal', label: 'Metal' },
            ]}
            value={props.survey.db.enclosure}
            onChange={(key) => set('db', { enclosure: key as never })}
            hint="Metal means the node needs an external antenna, and the BOM below will say so."
          />
          {numberField('Free DIN modules', 'db', 'freeModules', props.survey.db.freeModules)}
          {numberField(
            'Circuits to be switched',
            'db',
            'switchedCircuits',
            props.survey.db.switchedCircuits,
            'Each one costs two DIN modules of contactor.',
          )}
          <Choice
            label="RCCB present?"
            options={[
              { key: 'yes', label: 'Yes' },
              { key: 'no', label: 'No' },
            ]}
            value={
              props.survey.db.rccbPresent === null
                ? null
                : props.survey.db.rccbPresent
                  ? 'yes'
                  : 'no'
            }
            onChange={(key) => set('db', { rccbPresent: key === 'yes' })}
          />
          {props.survey.db.rccbPresent === true ? (
            <Choice
              label="Test button pressed — did it trip?"
              options={[
                { key: 'yes', label: 'Yes' },
                { key: 'no', label: 'No' },
              ]}
              value={
                props.survey.db.rccbTripsOnTest === null
                  ? null
                  : props.survey.db.rccbTripsOnTest
                    ? 'yes'
                    : 'no'
              }
              onChange={(key) => set('db', { rccbTripsOnTest: key === 'yes' })}
              hint="An RCCB that does not trip on test is protecting nobody. It is a safety finding."
            />
          ) : null}
        </View>
      ) : null}

      {tab === 'inverter' ? (
        <View>
          <Choice
            label="Inverter present?"
            options={[
              { key: 'yes', label: 'Yes' },
              { key: 'no', label: 'No' },
            ]}
            value={
              props.survey.inverter.present === null
                ? null
                : props.survey.inverter.present
                  ? 'yes'
                  : 'no'
            }
            onChange={(key) => set('inverter', { present: key === 'yes' })}
          />
          {props.survey.inverter.present === true ? (
            <View>
              <Choice
                label="Waveform"
                options={[
                  { key: 'pure_sine', label: 'Pure sine' },
                  { key: 'modified_sine', label: 'Modified / square' },
                  { key: 'unknown', label: 'Cannot determine' },
                ]}
                value={props.survey.inverter.waveform}
                onChange={(key) => set('inverter', { waveform: key as never })}
                hint="Do not guess from the price or the brand. If unknown, the default assumption is modified sine — quote on that basis."
              />
              <Choice
                label="Does the changeover switch neutral as well as live?"
                options={[
                  { key: 'single_pole', label: 'Single-pole (live only)' },
                  { key: 'double_pole', label: 'Double-pole' },
                ]}
                value={props.survey.inverter.changeoverSwitchesNeutral}
                onChange={(key) => set('inverter', { changeoverSwitchesNeutral: key as never })}
                hint="On a double-pole changeover the grid-side sense needs its own grid neutral. Get this wrong and the app shows a stable, plausible, fictitious grid voltage during every outage."
              />
            </View>
          ) : null}
        </View>
      ) : null}

      {tab === 'water' ? (
        <View>
          {numberField('Overhead tank (L)', 'water', 'overheadLitres', props.survey.water.overheadLitres)}
          {numberField(
            'Sensor to MAX water level (cm)',
            'water',
            'sensorToMaxWaterCm',
            props.survey.water.sensorToMaxWaterCm,
            'Must be at least 20 cm. Closer than that and the tank reads unknown when full.',
          )}
          {numberField(
            'Sensor to tank bottom (cm)',
            'water',
            'sensorToBottomCm',
            props.survey.water.sensorToBottomCm,
            'Must be no more than 400 cm.',
          )}
          {numberField('Cable route, tank to node (m)', 'water', 'cableRouteM', props.survey.water.cableRouteM)}
        </View>
      ) : null}

      {tab === 'network' ? (
        <View>
          <Choice
            label="Is the router on the inverter rail?"
            options={[
              { key: 'yes', label: 'Yes' },
              { key: 'no', label: 'No' },
            ]}
            value={
              props.survey.network.routerOnInverterRail === null
                ? null
                : props.survey.network.routerOnInverterRail
                  ? 'yes'
                  : 'no'
            }
            onChange={(key) => set('network', { routerOnInverterRail: key === 'yes' })}
            hint="If the router dies in every outage, remote visibility dies with it and every outage becomes a support call."
          />
          <Choice
            label="Does the router have its own UPS?"
            options={[
              { key: 'yes', label: 'Yes' },
              { key: 'no', label: 'No' },
            ]}
            value={
              props.survey.network.routerHasOwnUps === null
                ? null
                : props.survey.network.routerHasOwnUps
                  ? 'yes'
                  : 'no'
            }
            onChange={(key) => set('network', { routerHasOwnUps: key === 'yes' })}
          />
        </View>
      ) : null}

      {tab === 'findings' ? (
        <View>
          {validation.findings.length === 0 ? (
            <Notice tone="ok" title="Nothing raised yet" detail="Findings appear here the moment a measurement crosses a threshold." />
          ) : null}
          {validation.findings.map((finding) => (
            <Card key={finding.id}>
              <Text style={[styles.severity, severityStyle(finding.severity)]}>
                {finding.severity.replace('_', ' ')}
              </Text>
              <Text style={styles.findingText}>{finding.text}</Text>
              {finding.action !== null ? (
                <Text style={styles.action}>What to do: {finding.action}</Text>
              ) : null}
              {finding.photoNumbers.length > 0 ? (
                <Text style={styles.photos}>
                  Photograph {finding.photoNumbers.join(', ')} evidences this.
                </Text>
              ) : null}
            </Card>
          ))}
          <SectionTitle>Blocking</SectionTitle>
          {validation.blockers.length === 0 ? (
            <Notice tone="ok" title="Nothing is blocking" />
          ) : null}
          {validation.blockers.map((blocker) => (
            <Card key={blocker.id}>
              <Text style={styles.blockerWhat}>{blocker.what}</Text>
              <Text style={styles.action}>
                Stops the {blocker.stops}. {blocker.remedy}
              </Text>
            </Card>
          ))}
        </View>
      ) : null}

      {tab === 'bom' ? (
        <View>
          {gaps.map((gap) => (
            <Notice key={gap} tone="warn" title="Cannot be derived yet" detail={gap} />
          ))}
          {bom.map((line) => (
            <Card key={line.device}>
              <View style={styles.bomTop}>
                <Text style={styles.bomDevice}>{line.device}</Text>
                <Text style={styles.bomQty}>× {line.quantity}</Text>
              </View>
              <Text style={styles.bomWhere}>{line.where}</Text>
              <Text style={styles.bomWhy}>Because {line.because}</Text>
            </Card>
          ))}
        </View>
      ) : null}
    </Screen>
  );
}

function severityStyle(severity: string): { color: string } {
  if (severity === 'safety') {
    return { color: palette.danger };
  }
  if (severity === 'blocks_install') {
    return { color: palette.warn };
  }
  return { color: palette.textDim };
}

const styles = StyleSheet.create({
  tabs: { flexDirection: 'row', flexWrap: 'wrap', marginBottom: 12 },
  tab: {
    color: palette.textDim,
    fontSize: 13,
    paddingHorizontal: 10,
    paddingVertical: 8,
    marginRight: 6,
    marginBottom: 6,
    borderRadius: 6,
    borderWidth: 1,
    borderColor: palette.line,
    backgroundColor: palette.surface,
  },
  tabActive: { color: palette.accent, borderColor: palette.accent, fontWeight: '700' },
  unknown: { color: palette.accent, fontSize: 12, marginTop: -8, marginBottom: 12 },
  severity: { fontSize: 12, fontWeight: '700', textTransform: 'uppercase' },
  findingText: { color: palette.text, fontSize: 14, marginTop: 6, lineHeight: 20 },
  action: { color: palette.textDim, fontSize: 12, marginTop: 6, lineHeight: 18 },
  photos: { color: palette.accent, fontSize: 12, marginTop: 6 },
  blockerWhat: { color: palette.text, fontSize: 14, fontWeight: '600', lineHeight: 20 },
  bomTop: { flexDirection: 'row', justifyContent: 'space-between' },
  bomDevice: { color: palette.text, fontSize: 15, fontWeight: '600', flex: 1 },
  bomQty: { color: palette.text, fontSize: 15, fontWeight: '700' },
  bomWhere: { color: palette.textDim, fontSize: 12, marginTop: 4 },
  bomWhy: { color: palette.quiet, fontSize: 12, marginTop: 4, lineHeight: 17 },
});
