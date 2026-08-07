/**
 * §15 — the photographs, with the reason each one exists on the row.
 *
 * The sheet's "why it matters later" column is reproduced against every shot,
 * because a photograph checklist without it is a chore, and a chore gets half
 * done by the twentieth job. "DB with the cover off" is forgettable; "the
 * single most-referenced photo on any job — it is how the office checks the
 * free DIN width before anyone travels with a contactor" is not.
 *
 * Photographs stay on the phone. Uploading is an outbox item and is never
 * required to finish the survey or take a signature, because the whole point is
 * that this works at a house with no internet.
 */

import React from 'react';
import { StyleSheet, Text, View } from 'react-native';

import { pendingUploads, photoStatus } from '../photos';
import { palette } from '../ui';
import type { Survey } from '../types';
import { BigButton, Card, Notice, Screen, SectionTitle } from './components';

export interface PhotosScreenProps {
  readonly survey: Survey;
  /** Open the camera for one requirement. Resolves with a local file URI. */
  readonly onCapture: (photoNumber: number) => Promise<string | null>;
  readonly onRecorded: (photoNumber: number, localUri: string) => Promise<void>;
}

export function PhotosScreen(props: PhotosScreenProps): React.ReactElement {
  const statuses = photoStatus(props.survey);
  const outstanding = statuses.filter((status) => !status.satisfied);
  const waiting = pendingUploads(props.survey);

  return (
    <Screen
      title="Photographs"
      step={`${statuses.length - outstanding.length} OF ${statuses.length} DONE`}
      banner={
        outstanding.length === 0 ? (
          <Notice tone="ok" title="Every mandatory photograph is taken" />
        ) : (
          <Notice
            tone="warn"
            title={`${outstanding.length} photograph(s) still needed`}
            detail="These block handover. Each one answers a specific question that will be asked later by someone who is not standing in this house."
          />
        )
      }
    >
      {waiting.length > 0 ? (
        <Notice
          tone="ok"
          title={`${waiting.length} photograph(s) held on this phone`}
          detail="They upload when there is a link. Nothing about the survey or the handover waits for that."
        />
      ) : null}

      <SectionTitle>Still needed</SectionTitle>
      {outstanding.map((status) => (
        <Card key={status.requirement.number}>
          <View style={styles.top}>
            <Text style={styles.number}>{status.requirement.number}</Text>
            <Text style={styles.what}>{status.requirement.what}</Text>
          </View>
          <Text style={styles.why}>{status.requirement.why}</Text>
          {status.needed > 1 ? (
            <Text style={styles.count}>
              {status.taken} of {status.needed} taken — one per{' '}
              {status.requirement.perItem === 'board'
                ? 'switch board'
                : status.requirement.perItem === 'ac'
                  ? 'air conditioner'
                  : 'room'}
            </Text>
          ) : null}
          <BigButton
            label="Take it now"
            onPress={() => {
              void (async () => {
                const uri = await props.onCapture(status.requirement.number);
                if (uri !== null) {
                  await props.onRecorded(status.requirement.number, uri);
                }
              })();
            }}
          />
        </Card>
      ))}

      <SectionTitle>Taken</SectionTitle>
      {statuses
        .filter((status) => status.satisfied)
        .map((status) => (
          <Card key={status.requirement.number}>
            <View style={styles.top}>
              <Text style={[styles.number, styles.done]}>{status.requirement.number}</Text>
              <Text style={styles.what}>{status.requirement.what}</Text>
            </View>
            {status.photos.map((photo) => (
              <Text key={photo.filename} style={styles.file}>
                {photo.filename}
                {photo.uploaded ? '' : ' · on this phone, not uploaded yet'}
              </Text>
            ))}
          </Card>
        ))}
    </Screen>
  );
}

const styles = StyleSheet.create({
  top: { flexDirection: 'row', alignItems: 'center' },
  number: {
    color: palette.warn,
    fontSize: 15,
    fontWeight: '700',
    width: 30,
  },
  done: { color: palette.ok },
  what: { color: palette.text, fontSize: 15, fontWeight: '600', flex: 1, lineHeight: 20 },
  why: { color: palette.textDim, fontSize: 12, marginTop: 8, lineHeight: 18 },
  count: { color: palette.warn, fontSize: 12, marginTop: 8 },
  file: { color: palette.textDim, fontSize: 12, marginTop: 6 },
});
