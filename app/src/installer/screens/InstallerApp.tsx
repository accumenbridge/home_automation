/**
 * Installer mode.
 *
 * Six destinations and a four-step provisioning flow inside the first of them.
 * Navigation is state, not a library, for the same reason it is in the Business
 * shell: it keeps the whole thing buildable and testable without a native
 * dependency.
 *
 * The header is the important part. It says, permanently, whether the hub and
 * the internet are reachable and how many things are held on the phone —
 * because the single most common mistake an installer can make with this app is
 * to believe that a missing network means a failed step.
 */

import React, { useEffect, useState } from 'react';
import { Pressable, StyleSheet, Text, View } from 'react-native';

import { markUnknown, setExpectation, upsertFinding } from '../survey';
import { recordPhoto } from '../photos';
import { validate } from '../validate';
import { connectivityLine, palette } from '../ui';
import type { OutboxSnapshot, SyncTarget } from '../outbox';
import type { InstallSession, ProvisionedNode, SessionState } from '../session';
import type { Signature, Survey } from '../types';
import { ChecklistScreen } from './ChecklistScreen';
import { OutboxScreen } from './OutboxScreen';
import { PhotosScreen } from './PhotosScreen';
import { RoomAssignScreen } from './RoomAssignScreen';
import { ScanScreen } from './ScanScreen';
import { SignOffScreen } from './SignOffScreen';
import { SignalTestScreen } from './SignalTestScreen';
import { SurveyScreen } from './SurveyScreen';

export type InstallerTab = 'provision' | 'survey' | 'photos' | 'checklist' | 'signoff' | 'outbox';

const TABS: readonly { key: InstallerTab; label: string }[] = [
  { key: 'provision', label: 'Devices' },
  { key: 'survey', label: 'Survey' },
  { key: 'photos', label: 'Photos' },
  { key: 'checklist', label: 'Checks' },
  { key: 'signoff', label: 'Handover' },
  { key: 'outbox', label: 'Outbox' },
];

export interface InstallerAppProps {
  readonly session: InstallSession;
  readonly now: () => number;
  /** Platform hooks. Every one of them is allowed to fail or be cancelled. */
  readonly onScanRequest: () => Promise<string | null>;
  readonly onSampleRssi: () => Promise<number | null>;
  readonly onCapturePhoto: (photoNumber: number) => Promise<string | null>;
  readonly onCaptureSignature: (who: 'surveyor' | 'customer') => Promise<Signature | null>;
  readonly onHandoverReady: (survey: Survey, customerCopy: string) => Promise<void>;
  readonly sync: SyncTarget;
  /** Seconds the phone has been still, fed from the platform's motion sensor. */
  readonly settleSeconds: number;
}

type ProvisionStep =
  | { kind: 'list' }
  | { kind: 'room'; node: ProvisionedNode }
  | { kind: 'signal'; node: ProvisionedNode };

export function InstallerApp(props: InstallerAppProps): React.ReactElement {
  const [state, setState] = useState<SessionState>(props.session.snapshot());
  const [outbox, setOutbox] = useState<OutboxSnapshot>(props.session.outbox.snapshot());
  const [tab, setTab] = useState<InstallerTab>('provision');
  const [step, setStep] = useState<ProvisionStep>({ kind: 'list' });

  useEffect(() => props.session.subscribe(setState), [props.session]);
  useEffect(() => props.session.outbox.subscribe(setOutbox), [props.session]);

  const now = props.now();
  const connectivity = connectivityLine(state.reachability);
  const currentNode = (name: string): ProvisionedNode | undefined =>
    state.nodes.find((node) => node.name === name);

  return (
    <View style={styles.root}>
      <View style={[styles.status, connectivity.tone === 'ok' ? styles.statusOk : styles.statusWarn]}>
        <Text style={styles.statusText}>{connectivity.text}</Text>
        <Text style={styles.statusCount}>
          {outbox.ops.length === 0
            ? 'Nothing is waiting to be sent.'
            : `${outbox.ops.length} item(s) held on this phone.`}
        </Text>
      </View>

      <View style={styles.body}>
        {tab === 'provision' && step.kind === 'list' ? (
          <ScanScreen
            nodes={state.nodes}
            reachability={state.reachability}
            onScanRequest={props.onScanRequest}
            onScanned={async (payload) => {
              const node = await props.session.scan(payload);
              setStep({ kind: 'room', node });
            }}
            onContinue={(node) => setStep({ kind: 'room', node })}
          />
        ) : null}

        {tab === 'provision' && step.kind === 'room' ? (
          <RoomAssignScreen
            node={currentNode(step.node.name) ?? step.node}
            knownRooms={state.nodes
              .map((node) => node.room)
              .filter((room): room is string => room !== null)}
            onAssign={async (room) => {
              await props.session.assignRoom(step.node.name, room);
              const updated = props.session.snapshot().nodes.find(
                (node) => node.name === step.node.name,
              );
              setStep({ kind: 'signal', node: updated ?? step.node });
            }}
            onBack={() => setStep({ kind: 'list' })}
          />
        ) : null}

        {tab === 'provision' && step.kind === 'signal' ? (
          <SignalTestScreen
            nodeName={step.node.name}
            settleSeconds={props.settleSeconds}
            reading={
              state.survey.signal.find((reading) => reading.id === `sig_${step.node.name}`) ?? null
            }
            onSample={props.onSampleRssi}
            onRecord={async (dbm, which, settleSeconds) => {
              await props.session.recordSignal(step.node.name, dbm, which, settleSeconds);
            }}
            onContinue={() => {
              void (async () => {
                await props.session.commitToHub(step.node.name);
                await props.session.sync(props.sync);
                setStep({ kind: 'list' });
              })();
            }}
          />
        ) : null}

        {tab === 'survey' ? (
          <SurveyScreen
            survey={state.survey}
            now={now}
            onChange={(mutate) => props.session.updateSurvey(mutate)}
            onMarkUnknown={(field, why) =>
              props.session.updateSurvey((survey) => markUnknown(survey, field, why, now))
            }
          />
        ) : null}

        {tab === 'photos' ? (
          <PhotosScreen
            survey={state.survey}
            onCapture={props.onCapturePhoto}
            onRecorded={async (photoNumber, localUri) => {
              await props.session.updateSurvey((survey) => ({
                ...survey,
                photos: [
                  ...survey.photos,
                  recordPhoto(survey, { number: photoNumber, localUri, takenAt: now }),
                ],
                revision: survey.revision + 1,
                updatedAt: now,
              }));
            }}
          />
        ) : null}

        {tab === 'checklist' ? (
          <ChecklistScreen
            survey={state.survey}
            state={state.checklist}
            reachability={state.reachability}
            onTick={(id) => props.session.tickCheck(id)}
            onUntick={(id) => props.session.untickCheck(id)}
            onDefer={(id, reason) => props.session.deferCheck(id, reason)}
          />
        ) : null}

        {tab === 'signoff' ? (
          <SignOffScreen
            survey={mergeAutomaticFindings(state.survey, now)}
            checklist={state.checklist}
            reachability={state.reachability}
            now={now}
            onToggleExpectation={(id, said) =>
              props.session.updateSurvey((survey) => setExpectation(survey, id, { said }, now))
            }
            onFindingTold={(findingId) =>
              props.session.updateSurvey((survey) => {
                const finding = survey.findings.find((entry) => entry.id === findingId);
                if (finding === undefined) {
                  return survey;
                }
                return upsertFinding(
                  survey,
                  { ...finding, customerTold: !finding.customerTold, automatic: false },
                  now,
                );
              })
            }
            onCaptureSignature={props.onCaptureSignature}
            onSigned={async (signed, customerCopy) => {
              await props.session.updateSurvey(() => signed);
              await props.onHandoverReady(signed, customerCopy);
            }}
          />
        ) : null}

        {tab === 'outbox' ? (
          <OutboxScreen
            snapshot={outbox}
            reachability={state.reachability}
            lastSyncAt={state.lastSyncAt}
            lastSyncError={state.lastSyncError}
            now={now}
            onSync={async () => {
              await props.session.sync(props.sync);
            }}
            onDiscard={(id) => props.session.outbox.discard(id)}
          />
        ) : null}
      </View>

      <View style={styles.tabs}>
        {TABS.map((entry) => (
          <Pressable
            key={entry.key}
            accessibilityRole="tab"
            accessibilityState={{ selected: tab === entry.key }}
            style={styles.tab}
            onPress={() => {
              setTab(entry.key);
              if (entry.key === 'provision') {
                setStep({ kind: 'list' });
              }
            }}
          >
            <Text style={[styles.tabText, tab === entry.key ? styles.tabTextActive : null]}>
              {entry.label}
            </Text>
          </Pressable>
        ))}
      </View>
    </View>
  );
}

/**
 * Fold the automatic findings into the survey the sign-off screen sees.
 *
 * Done here rather than on every keystroke so that a half-typed voltage does
 * not raise and un-raise a safety finding under the surveyor's finger; the
 * handover screen is the point at which the list has to be complete.
 */
function mergeAutomaticFindings(survey: Survey, at: number): Survey {
  let merged = survey;
  for (const finding of validate(survey, at).findings) {
    merged = upsertFinding(merged, finding, at);
  }
  return merged;
}

const styles = StyleSheet.create({
  root: { flex: 1, backgroundColor: palette.bg },
  status: { paddingHorizontal: 14, paddingTop: 12, paddingBottom: 10 },
  statusOk: { backgroundColor: '#e6f4ec' },
  statusWarn: { backgroundColor: '#fdf3e3' },
  statusText: { color: palette.text, fontSize: 13, lineHeight: 18 },
  statusCount: { color: palette.textDim, fontSize: 12, marginTop: 4 },
  body: { flex: 1 },
  tabs: {
    flexDirection: 'row',
    borderTopWidth: 1,
    borderTopColor: palette.line,
    backgroundColor: palette.surface,
  },
  tab: { flex: 1, paddingVertical: 12, alignItems: 'center' },
  tabText: { color: palette.textDim, fontSize: 11 },
  tabTextActive: { color: palette.accent, fontWeight: '700' },
});
