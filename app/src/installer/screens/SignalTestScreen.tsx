/**
 * Step 3 — the signal test, done the way §7.1 says to do it.
 *
 * The screen enforces the method rather than trusting it: three readings, ten
 * seconds settled, and a second set with the cover on or the plate back. Until
 * all of that exists it shows **no verdict at all** and names what is missing,
 * because a green "PASS" derived from one optimistic reading taken in the
 * middle of the room is worse than no verdict — it is a verdict the office will
 * rely on.
 *
 * The RSSI itself comes from the platform (`onSample`); on Android that is the
 * WiFi manager, on iOS it is a hardware-specific call or a manual entry. Either
 * way this screen does not care, which is what makes it testable.
 */

import React, { useState } from 'react';
import { StyleSheet, Text, View } from 'react-native';

import { REQUIRED_SAMPLES, REQUIRED_SETTLE_SECONDS, summarise } from '../signal';
import { palette, rssiSentence, verdictColour, verdictLabel } from '../ui';
import type { SignalReading } from '../types';
import { BigButton, Card, Notice, Screen, SectionTitle } from './components';

export interface SignalTestScreenProps {
  readonly nodeName: string;
  readonly reading: SignalReading | null;
  /** Take one RSSI sample. Returns dBm, or null when the radio said nothing. */
  readonly onSample: () => Promise<number | null>;
  readonly onRecord: (dbm: number, which: 'open' | 'covered', settleSeconds: number) => Promise<void>;
  readonly onContinue: () => void;
  /** Seconds the phone has been held still. The screen counts it; we display it. */
  readonly settleSeconds: number;
}

export function SignalTestScreen(props: SignalTestScreenProps): React.ReactElement {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const summary = props.reading === null ? null : summarise(props.reading);
  const settled = props.settleSeconds >= REQUIRED_SETTLE_SECONDS;

  const take = async (which: 'open' | 'covered'): Promise<void> => {
    setBusy(true);
    try {
      const dbm = await props.onSample();
      if (dbm === null) {
        setError('The phone did not return a signal reading. Try again, or type it in.');
        return;
      }
      await props.onRecord(dbm, which, props.settleSeconds);
      setError(null);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Screen step="STEP 3 OF 4" title={`Signal at ${props.nodeName}`}>
      {error !== null ? <Notice tone="error" title={error} /> : null}

      <Notice
        tone="warn"
        title="Hold the phone exactly where the node will sit"
        detail="Not in the middle of the room. Same position, same orientation. Wait for the reading to settle before you keep it."
      />

      <Card>
        <Text style={styles.settle}>
          {settled
            ? `Settled (${props.settleSeconds}s). Readings taken now count.`
            : `Hold still — ${REQUIRED_SETTLE_SECONDS - props.settleSeconds}s more before a reading counts.`}
        </Text>
        <BigButton
          label="Take a reading (cover off)"
          disabled={busy}
          onPress={() => void take('open')}
        />
        <BigButton
          label="Take a reading (cover on / plate back)"
          disabled={busy}
          tone={palette.warn}
          detail="Metal costs 15–25 dB, and the node lives behind it."
          onPress={() => void take('covered')}
        />
      </Card>

      <SectionTitle>Readings</SectionTitle>
      <Card>
        <Text style={styles.row}>
          Cover off: {format(props.reading?.openSamples ?? [])} — {REQUIRED_SAMPLES} needed
        </Text>
        <Text style={styles.row}>
          Cover on: {format(props.reading?.coveredSamples ?? [])}
        </Text>
        <Text style={styles.sentence}>{rssiSentence(summary?.effectiveDbm ?? null)}</Text>
        {summary !== null && summary.coverPenaltyDb !== null ? (
          <Text style={styles.row}>
            The cover costs {summary.coverPenaltyDb} dB here.
          </Text>
        ) : null}
      </Card>

      {summary !== null && summary.verdict !== null ? (
        <View style={[styles.verdict, { borderColor: verdictColour[summary.verdict] }]}>
          <Text style={[styles.verdictText, { color: verdictColour[summary.verdict] }]}>
            {verdictLabel[summary.verdict]}
          </Text>
          <Text style={styles.remedy}>{summary.remedy}</Text>
        </View>
      ) : (
        <Notice
          tone="warn"
          title="No verdict yet"
          detail={
            summary === null
              ? 'No readings taken.'
              : `The method is not complete: ${summary.methodProblems.join('; ')}. A verdict from an incomplete reading is a verdict the office will rely on and it will be wrong.`
          }
        />
      )}

      <BigButton
        label="Done — add this module to the hub"
        disabled={summary === null || summary.verdict === null || summary.verdict === 'fail'}
        detail={
          summary?.verdict === 'fail'
            ? 'This position failed. Move it or quote a mesh node; do not fit it here.'
            : 'Queued on this phone. It goes to the hub the moment the hub is reachable.'
        }
        onPress={props.onContinue}
      />
    </Screen>
  );
}

function format(samples: readonly number[]): string {
  return samples.length === 0 ? 'none yet' : samples.map((sample) => `${sample}`).join(', ');
}

const styles = StyleSheet.create({
  settle: { color: palette.text, fontSize: 14, fontWeight: '600' },
  row: { color: palette.textDim, fontSize: 13, marginTop: 6 },
  sentence: { color: palette.text, fontSize: 14, marginTop: 10, lineHeight: 20 },
  verdict: {
    borderWidth: 2,
    borderRadius: 8,
    padding: 14,
    marginTop: 4,
    backgroundColor: palette.surface,
  },
  verdictText: { fontSize: 18, fontWeight: '700' },
  remedy: { color: palette.textDim, fontSize: 13, marginTop: 6, lineHeight: 19 },
});
