/**
 * The commissioning checklist.
 *
 * Every row says three things: what to do, whether it can be done *now*, and —
 * when it cannot — that it is deferrable and why. That last part is the whole
 * design. An installer at a house with no router has a list where five items
 * are greyed out, and the difference between "these failed" and "these wait for
 * a router that arrives Thursday" is the difference between a wasted afternoon
 * and a finished job.
 *
 * Blocking items cannot be deferred at all, and the button says so rather than
 * being merely absent.
 */

import React, { useState } from 'react';
import { StyleSheet, Text, View } from 'react-native';

import { checklistProgress, type ChecklistState, type Reachability } from '../checklist';
import { dependencyColour, dependencyLabel, palette } from '../ui';
import type { Survey } from '../types';
import { BigButton, CheckRow, Field, Notice, Screen, SectionTitle } from './components';

export interface ChecklistScreenProps {
  readonly survey: Survey;
  readonly state: ChecklistState;
  readonly reachability: Reachability;
  readonly onTick: (id: string) => Promise<void>;
  readonly onUntick: (id: string) => Promise<void>;
  readonly onDefer: (id: string, reason: string) => Promise<void>;
}

export function ChecklistScreen(props: ChecklistScreenProps): React.ReactElement {
  const [deferring, setDeferring] = useState<string | null>(null);
  const [reason, setReason] = useState('');
  const [error, setError] = useState<string | null>(null);
  const progress = checklistProgress(props.survey, props.state, props.reachability);

  const sections = [...new Set(progress.rows.map((row) => row.item.section))];

  return (
    <Screen
      title="Commissioning"
      step={`${progress.done} OF ${progress.total} DONE`}
      banner={
        progress.blockers.length === 0 ? (
          <Notice
            tone="ok"
            title="Every blocking check is done"
            detail="The job can be handed over once the photographs and the expectations are complete."
          />
        ) : (
          <Notice
            tone="warn"
            title={`${progress.blockers.length} check(s) still block handover`}
            detail="These cannot be left for later. They are the ones that stop a job being handed over half done."
          />
        )
      }
    >
      {error !== null ? <Notice tone="error" title={error} /> : null}

      {sections.map((section) => (
        <View key={section}>
          <SectionTitle>{section}</SectionTitle>
          {progress.rows
            .filter((row) => row.item.section === section)
            .map((row) => (
              <View key={row.item.id}>
                <CheckRow
                  label={row.item.label}
                  detail={row.item.detail}
                  checked={row.done}
                  tone={row.item.blocking ? palette.ok : palette.accent}
                  onToggle={() => {
                    void (row.done ? props.onUntick(row.item.id) : props.onTick(row.item.id));
                  }}
                  trailing={
                    <View style={styles.trailing}>
                      <Text
                        style={[
                          styles.dependency,
                          { color: dependencyColour[row.item.needs] },
                        ]}
                      >
                        {dependencyLabel[row.item.needs]}
                        {row.item.blocking ? ' · blocks handover' : ''}
                      </Text>
                      {!row.doableNow && !row.done ? (
                        <Text style={styles.whyNot}>{row.whyNotNow}</Text>
                      ) : null}
                      {row.deferred ? (
                        <Text style={styles.deferred}>
                          Left for later: {row.deferralReason}
                        </Text>
                      ) : null}
                      {!row.done && !row.item.blocking && !row.deferred ? (
                        <Text
                          accessibilityRole="button"
                          style={styles.deferLink}
                          onPress={() => {
                            setDeferring(row.item.id);
                            setReason('');
                          }}
                        >
                          Leave this for later
                        </Text>
                      ) : null}
                      {!row.done && row.item.blocking && !row.doableNow ? (
                        <Text style={styles.cannotDefer}>
                          This one cannot be left for later. Come back to it before you go.
                        </Text>
                      ) : null}
                    </View>
                  }
                />
                {deferring === row.item.id ? (
                  <View style={styles.deferBox}>
                    <Field
                      label="Why is it waiting?"
                      value={reason}
                      onChange={setReason}
                      placeholder="e.g. the broadband is installed on Thursday"
                      hint="This goes on the copy the customer keeps, so 'later' has a witness."
                    />
                    <BigButton
                      label="Save"
                      disabled={reason.trim().length === 0}
                      onPress={() => {
                        void (async () => {
                          try {
                            await props.onDefer(row.item.id, reason);
                            setDeferring(null);
                            setError(null);
                          } catch (caught) {
                            setError(caught instanceof Error ? caught.message : String(caught));
                          }
                        })();
                      }}
                    />
                  </View>
                ) : null}
              </View>
            ))}
        </View>
      ))}
    </Screen>
  );
}

const styles = StyleSheet.create({
  trailing: { marginTop: 8 },
  dependency: { fontSize: 12, fontWeight: '600' },
  whyNot: { color: palette.textDim, fontSize: 12, marginTop: 4, lineHeight: 17 },
  deferred: { color: palette.accent, fontSize: 12, marginTop: 4, lineHeight: 17 },
  deferLink: { color: palette.accent, fontSize: 13, marginTop: 8, fontWeight: '600' },
  cannotDefer: { color: palette.danger, fontSize: 12, marginTop: 6, lineHeight: 17 },
  deferBox: {
    backgroundColor: palette.surface,
    borderWidth: 1,
    borderColor: palette.line,
    borderRadius: 8,
    padding: 12,
    marginBottom: 10,
  },
});
