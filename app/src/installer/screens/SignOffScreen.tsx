/**
 * §18 and §19 — say it out loud, then sign.
 *
 * The expectations list is above the signature pad and not behind a link,
 * because the tick means "I said this to the customer" and the customer is
 * standing there. Every one of those lines is a support call that has already
 * happened at somebody's house.
 *
 * The screen refuses rather than warns. `signoff.ts` throws when something is
 * outstanding, and this screen shows the list; there is no "sign anyway",
 * because the customer is holding a pen and every incentive at that moment is
 * to press on.
 *
 * It works offline, end to end. The signature, the document hash and the
 * customer's copy are produced on the phone; sending them is an outbox item.
 */

import React, { useState } from 'react';
import { StyleSheet, Text, View } from 'react-native';

import { handoverNote, readiness, signOff, SignOffRefused } from '../signoff';
import type { ChecklistState, Reachability } from '../checklist';
import { EXPECTATIONS } from '../expectations';
import { palette } from '../ui';
import type { Signature, Survey } from '../types';
import { BigButton, Card, CheckRow, Field, Notice, Screen, SectionTitle } from './components';

export interface SignOffScreenProps {
  readonly survey: Survey;
  readonly checklist: ChecklistState;
  readonly reachability: Reachability;
  readonly now: number;
  readonly onToggleExpectation: (id: string, said: boolean) => Promise<void>;
  readonly onFindingTold: (findingId: string) => Promise<void>;
  /** Open the signature pad. Resolves with normalised strokes, or null. */
  readonly onCaptureSignature: (who: 'surveyor' | 'customer') => Promise<Signature | null>;
  readonly onSigned: (survey: Survey, customerCopy: string) => Promise<void>;
}

export function SignOffScreen(props: SignOffScreenProps): React.ReactElement {
  const [surveyorSignature, setSurveyorSignature] = useState<Signature | null>(null);
  const [customerSignature, setCustomerSignature] = useState<Signature | null>(null);
  const [quoteReference, setQuoteReference] = useState('');
  const [targetDate, setTargetDate] = useState('');
  const [error, setError] = useState<string | null>(null);

  const state = readiness(props.survey, props.checklist, props.reachability);
  const why = (id: string): string =>
    EXPECTATIONS.find((entry) => entry.id === id)?.because ?? '';

  const attempt = (): void => {
    if (surveyorSignature === null || customerSignature === null) {
      setError('Both signatures are needed.');
      return;
    }
    try {
      const signed = signOff(props.survey, props.checklist, props.reachability, {
        surveyor: surveyorSignature,
        customer: customerSignature,
        quoteReference: quoteReference.trim().length > 0 ? quoteReference.trim() : null,
        targetInstallDate: targetDate.trim().length > 0 ? targetDate.trim() : null,
        at: props.now,
      });
      void props.onSigned(signed, handoverNote(signed, state));
      setError(null);
    } catch (caught) {
      if (caught instanceof SignOffRefused) {
        setError(`${caught.blockers.length} thing(s) still outstanding — see the list above.`);
      } else {
        setError(caught instanceof Error ? caught.message : String(caught));
      }
    }
  };

  return (
    <Screen
      title="Handover"
      step={state.ok ? 'READY TO SIGN' : `${state.blockers.length} OUTSTANDING`}
      banner={
        state.ok ? (
          <Notice
            tone="ok"
            title="Everything is done"
            detail="You can sign here with no internet. The signed sheet is held on this phone and sent later."
          />
        ) : (
          <Notice
            tone="warn"
            title="Not ready to sign yet"
            detail="Everything below has to be true first. None of it needs a network."
          />
        )
      }
    >
      {error !== null ? <Notice tone="error" title={error} /> : null}

      {state.blockers.length > 0 ? (
        <>
          <SectionTitle>Outstanding</SectionTitle>
          {state.blockers.map((blocker) => (
            <Card key={blocker.id}>
              <Text style={styles.blocker}>{blocker.what}</Text>
              <Text style={styles.fix}>{blocker.fix}</Text>
            </Card>
          ))}
        </>
      ) : null}

      <SectionTitle>Safety findings — tell the customer, out loud</SectionTitle>
      {props.survey.findings.filter((finding) => finding.severity === 'safety').length === 0 ? (
        <Card>
          <Text style={styles.fix}>No safety findings on this site.</Text>
        </Card>
      ) : null}
      {props.survey.findings
        .filter((finding) => finding.severity === 'safety')
        .map((finding) => (
          <CheckRow
            key={finding.id}
            label={finding.text}
            detail={finding.action ?? undefined}
            checked={finding.customerTold}
            tone={palette.danger}
            onToggle={() => void props.onFindingTold(finding.id)}
          />
        ))}

      <SectionTitle>Said out loud (§18)</SectionTitle>
      {props.survey.expectations
        .filter((expectation) => expectation.applicable)
        .map((expectation) => (
          <CheckRow
            key={expectation.id}
            label={expectation.text}
            detail={why(expectation.id)}
            checked={expectation.said}
            onToggle={() => void props.onToggleExpectation(expectation.id, !expectation.said)}
          />
        ))}

      {state.deferred.length > 0 ? (
        <>
          <SectionTitle>Still to do — this goes on their copy</SectionTitle>
          {state.deferred.map((item) => (
            <Card key={item.id}>
              <Text style={styles.blocker}>{item.label}</Text>
              <Text style={styles.fix}>{item.reason}</Text>
            </Card>
          ))}
        </>
      ) : null}

      <SectionTitle>Signatures</SectionTitle>
      <Card>
        <Field label="Quote reference" value={quoteReference} onChange={setQuoteReference} />
        <Field
          label="Target install date"
          value={targetDate}
          onChange={setTargetDate}
          placeholder="YYYY-MM-DD"
        />
        <BigButton
          label={surveyorSignature === null ? 'Surveyor signs' : 'Surveyor signed — sign again'}
          tone={surveyorSignature === null ? palette.accent : palette.ok}
          onPress={() => {
            void (async () => {
              const signature = await props.onCaptureSignature('surveyor');
              if (signature !== null) {
                setSurveyorSignature(signature);
              }
            })();
          }}
        />
        <BigButton
          label={customerSignature === null ? 'Customer signs' : 'Customer signed — sign again'}
          tone={customerSignature === null ? palette.accent : palette.ok}
          onPress={() => {
            void (async () => {
              const signature = await props.onCaptureSignature('customer');
              if (signature !== null) {
                setCustomerSignature(signature);
              }
            })();
          }}
        />
      </Card>

      <BigButton
        label="Complete the handover"
        disabled={!state.ok || surveyorSignature === null || customerSignature === null}
        tone={palette.ok}
        detail="Produces the customer's copy on this phone. No network needed."
        onPress={attempt}
      />

      <View style={styles.preview}>
        <SectionTitle>What the customer will get</SectionTitle>
        <Text style={styles.previewText}>{handoverNote(props.survey, state)}</Text>
      </View>
    </Screen>
  );
}

const styles = StyleSheet.create({
  blocker: { color: palette.text, fontSize: 14, fontWeight: '600', lineHeight: 20 },
  fix: { color: palette.textDim, fontSize: 12, marginTop: 6, lineHeight: 18 },
  preview: { marginTop: 20 },
  previewText: {
    color: palette.textDim,
    fontSize: 12,
    lineHeight: 18,
    backgroundColor: palette.surface,
    borderWidth: 1,
    borderColor: palette.line,
    borderRadius: 8,
    padding: 12,
  },
});
