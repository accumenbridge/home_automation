/**
 * One incident, and the decision it is waiting for.
 *
 * The screen's job is to make a decision defensible. It shows the counts, the
 * basket the till rang, where the rupee figure came from, and how good the
 * camera's view was — and it puts the dismissal note field in front of the
 * dismiss button rather than behind a confirmation dialog, because
 * `review.ts` will refuse a dismissal without a reason and a rejection after
 * the tap is a worse experience than a field before it.
 */

import React, { useState } from 'react';
import { StyleSheet, Text, TextInput, View } from 'react-native';

import { formatRupees } from '../../i18n';
import { availableActions, MIN_DISMISSAL_NOTE, ownerOf } from '../review';
import {
  agoLabel,
  basisLabel,
  confidenceLabel,
  countsLabel,
  incidentValueLabel,
  palette,
  statusColour,
  statusLabel,
} from '../ui';
import type { Incident, PosTransaction, ReviewAction } from '../types';
import { Banner, Button, Card, Fact, Pill, Screen, SectionTitle } from './components';

export interface IncidentDetailScreenProps {
  readonly incident: Incident;
  /** The basket, when the phone has it. `null` when only the summary loaded. */
  readonly transaction: PosTransaction | null;
  readonly actor: string;
  readonly now: number;
  readonly onReview: (action: ReviewAction, note: string | null) => void;
  /** Play the clip. Served off the vision box on the LAN; never uploaded. */
  readonly onPlayClip: ((clipId: string) => void) | null;
  readonly clipAvailableOnLan: boolean;
}

const ACTION_LABEL: Readonly<Record<ReviewAction, string>> = {
  claim: 'I am looking at this',
  confirm: 'Confirm the loss',
  dismiss: 'Not a loss',
  escalate: 'Escalate',
  reopen: 'Reopen',
};

const ACTION_TONE: Readonly<Record<ReviewAction, string>> = {
  claim: palette.accent,
  confirm: palette.danger,
  dismiss: palette.quiet,
  escalate: palette.warn,
  reopen: palette.accent,
};

export function IncidentDetailScreen(props: IncidentDetailScreenProps): React.ReactElement {
  const [note, setNote] = useState('');
  const { incident } = props;
  const actions = availableActions(incident);
  const noteTooShort = note.trim().length < MIN_DISMISSAL_NOTE;

  return (
    <Screen title={incidentValueLabel(incident)} subtitle={`${incident.siteName} · ${incident.tillId}`}>
      <Card>
        <View style={styles.top}>
          <Pill label={statusLabel[incident.status]} colour={statusColour[incident.status]} />
          <Text style={styles.when}>{agoLabel(incident.at, props.now)}</Text>
        </View>
        <Text style={styles.counts}>{countsLabel(incident)}</Text>
        <Text style={styles.confidence}>{confidenceLabel(incident.confidence)}</Text>
      </Card>

      {incident.rupees === null ? (
        <Banner
          tone="warn"
          title="This incident has no rupee figure"
          detail="Nothing in the POS export could price these items, so none is shown. Treat it as unvalued, not as worthless."
        />
      ) : null}

      <SectionTitle>Where the figure comes from</SectionTitle>
      <Card>
        <Fact label="Value" value={incidentValueLabel(incident)} />
        <Fact label="Worked out from" value={basisLabel(incident)} />
        {incident.confirmedRupees !== null ? (
          <Fact
            label="Approved figure"
            value={`${formatRupees(incident.confirmedRupees)} — frozen when this was confirmed, so a later POS correction cannot move it`}
          />
        ) : null}
      </Card>

      <SectionTitle>Evidence</SectionTitle>
      <Card>
        <Fact label="Camera" value={incident.cameraId ?? 'not recorded'} />
        <Fact
          label="Clip"
          value={
            incident.clipId === null
              ? 'no clip was written for this incident'
              : props.clipAvailableOnLan
                ? `${incident.clipId} — on the vision box at this branch`
                : `${incident.clipId} — on the branch's vision box. You are not on that network, so it cannot be played from here. Clips are never uploaded.`
          }
        />
        <Fact label="Till" value={incident.tillId} />
        <Fact label="Cashier" value={incident.cashierName ?? incident.cashierId ?? 'not identified'} />
        <Fact label="Basket" value={incident.posTransactionId ?? 'no basket matched'} />
      </Card>

      {incident.clipId !== null && props.clipAvailableOnLan && props.onPlayClip !== null ? (
        <Button
          label="Play the clip"
          onPress={() => props.onPlayClip?.(incident.clipId as string)}
        />
      ) : null}

      {props.transaction !== null ? (
        <>
          <SectionTitle>What the till rang</SectionTitle>
          <Card>
            {props.transaction.lines.length === 0 ? (
              <Text style={styles.dim}>The basket has no lines at all.</Text>
            ) : (
              props.transaction.lines.map((line, index) => (
                <View key={`${line.sku}-${index}`} style={styles.line}>
                  <Text style={[styles.lineName, line.voided ? styles.voided : null]}>
                    {line.description || line.sku}
                    {line.voided ? ' (voided)' : ''}
                  </Text>
                  <Text style={styles.lineValue}>{formatRupees(line.rupees)}</Text>
                </View>
              ))
            )}
            <View style={styles.line}>
              <Text style={styles.lineTotal}>Basket total</Text>
              <Text style={styles.lineTotal}>{formatRupees(props.transaction.totalRupees)}</Text>
            </View>
          </Card>
        </>
      ) : null}

      <SectionTitle>Decide</SectionTitle>
      {ownerOf(incident) !== null ? (
        <Text style={styles.dim}>{ownerOf(incident)} has this one.</Text>
      ) : null}
      <Card>
        <Text style={styles.noteLabel}>
          Reason (required to dismiss or reopen — it is the only signal that ever reaches the
          people tuning the rules)
        </Text>
        <TextInput
          style={styles.noteInput}
          value={note}
          onChangeText={setNote}
          multiline
          placeholder="e.g. the item was a returned bottle, not stock"
          placeholderTextColor={palette.quiet}
          accessibilityLabel="Review note"
        />
        <View style={styles.actions}>
          {actions.map((action) => (
            <Button
              key={action}
              label={ACTION_LABEL[action]}
              tone={ACTION_TONE[action]}
              disabled={(action === 'dismiss' || action === 'reopen') && noteTooShort}
              onPress={() => {
                props.onReview(action, note.trim().length > 0 ? note.trim() : null);
                setNote('');
              }}
            />
          ))}
        </View>
      </Card>

      {incident.review.length > 0 ? (
        <>
          <SectionTitle>History</SectionTitle>
          <Card>
            {incident.review.map((entry, index) => (
              <View key={index} style={styles.history}>
                <Text style={styles.historyLine}>
                  {entry.actor} · {entry.action} · {agoLabel(entry.at, props.now)}
                </Text>
                {entry.note !== null ? <Text style={styles.dim}>{entry.note}</Text> : null}
              </View>
            ))}
          </Card>
        </>
      ) : null}
    </Screen>
  );
}

const styles = StyleSheet.create({
  top: { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center' },
  when: { color: palette.quiet, fontSize: 12 },
  counts: { color: palette.text, fontSize: 14, marginTop: 8 },
  confidence: { color: palette.textDim, fontSize: 12, marginTop: 4 },
  dim: { color: palette.textDim, fontSize: 12, lineHeight: 17 },
  line: { flexDirection: 'row', justifyContent: 'space-between', paddingVertical: 4 },
  lineName: { color: palette.text, fontSize: 12, flex: 1, paddingRight: 8 },
  lineValue: { color: palette.textDim, fontSize: 12 },
  lineTotal: { color: palette.text, fontSize: 12, fontWeight: '700', marginTop: 6 },
  voided: { textDecorationLine: 'line-through', color: palette.quiet },
  noteLabel: { color: palette.textDim, fontSize: 11, lineHeight: 16, marginBottom: 6 },
  noteInput: {
    backgroundColor: palette.bg,
    borderWidth: 1,
    borderColor: palette.line,
    borderRadius: 6,
    color: palette.text,
    fontSize: 13,
    minHeight: 64,
    padding: 10,
    textAlignVertical: 'top',
  },
  actions: { flexDirection: 'row', flexWrap: 'wrap' },
  history: { paddingVertical: 5 },
  historyLine: { color: palette.text, fontSize: 12 },
});
