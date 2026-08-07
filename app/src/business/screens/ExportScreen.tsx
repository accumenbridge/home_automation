/**
 * Export.
 *
 * Two formats, and the screen says plainly which one to pick. CSV is UTF-8 and
 * loses nothing, including Malayalam names; PDF is the thing you forward to an
 * insurer, and it cannot draw Malayalam because the standard PDF fonts are
 * Latin-only. Saying that here, before the tap, is cheaper than a support call
 * about a page of question marks.
 *
 * Writing the file and opening the share sheet are platform calls and are
 * injected. This component decides *what the document contains*, which is the
 * part worth being sure about.
 */

import React, { useState } from 'react';
import { StyleSheet, Text, View } from 'react-native';

import {
  attendanceCsv,
  camerasCsv,
  incidentsCsv,
  incidentsPdf,
  type ReportContext,
} from '../reports';
import { buildFeed, type FeedFilter } from '../feed';
import { computeAttendance } from '../attendance';
import { rollupCameras } from '../cameras';
import { palette } from '../ui';
import type { AttendancePunch, CameraReport, Incident, Shift } from '../types';
import { Button, Card, Screen, SectionTitle, Banner } from './components';

/** What the screen hands to the platform. Bytes or text, plus a filename. */
export interface ExportPayload {
  readonly filename: string;
  readonly mimeType: 'text/csv' | 'application/pdf';
  readonly text?: string;
  readonly bytes?: Uint8Array;
}

export interface ExportScreenProps {
  readonly incidents: readonly Incident[];
  readonly punches: readonly AttendancePunch[];
  readonly shifts: readonly Shift[];
  readonly cameras: readonly CameraReport[];
  readonly filter: FeedFilter;
  readonly context: ReportContext;
  readonly onShare: (payload: ExportPayload) => Promise<void> | void;
}

export function ExportScreen(props: ExportScreenProps): React.ReactElement {
  const [lastExport, setLastExport] = useState<string | null>(null);
  const [failure, setFailure] = useState<string | null>(null);

  const stamp = new Date(props.context.generatedAt + props.context.utcOffsetMinutes * 60_000)
    .toISOString()
    .slice(0, 16)
    .replace(/[:T]/g, '-');

  const run = async (payload: ExportPayload): Promise<void> => {
    try {
      await props.onShare(payload);
      setLastExport(payload.filename);
      setFailure(null);
    } catch (error) {
      setFailure(error instanceof Error ? error.message : String(error));
    }
  };

  const feed = buildFeed(props.incidents, props.filter);
  const flattened = feed.groups.flatMap((group) => group.incidents);

  return (
    <Screen title="Export" subtitle={`${flattened.length} incidents in the current filter`}>
      {failure !== null ? (
        <Banner tone="error" title="The file could not be shared" detail={failure} />
      ) : null}
      {lastExport !== null ? (
        <Banner tone="info" title="Exported" detail={lastExport} />
      ) : null}

      <SectionTitle>Incidents</SectionTitle>
      <Card>
        <Text style={styles.body}>
          Exactly the rows behind the current filter, including the ones that could not be
          priced. Their rupee column is empty rather than zero, so a spreadsheet SUM() over it
          is right.
        </Text>
        <View style={styles.row}>
          <Button
            label="CSV"
            onPress={() =>
              void run({
                filename: `veyviz-incidents-${stamp}.csv`,
                mimeType: 'text/csv',
                text: incidentsCsv(flattened, props.context),
              })
            }
          />
          <Button
            label="PDF"
            onPress={() => {
              const doc = incidentsPdf(feed, props.context);
              void run({
                filename: `veyviz-incidents-${stamp}.pdf`,
                mimeType: 'application/pdf',
                bytes: doc.toBytes(),
              });
            }}
          />
        </View>
        <Text style={styles.caution}>
          The PDF uses the standard PDF fonts, which are Latin-only. Malayalam names will
          appear as question marks; the report says so on its own last page. Use the CSV when
          the names matter.
        </Text>
      </Card>

      <SectionTitle>Attendance</SectionTitle>
      <Card>
        <Text style={styles.body}>
          One row per person per day. Days with a missing punch carry an empty hours cell and a
          note, never a zero.
        </Text>
        <Button
          label="CSV"
          onPress={() =>
            void run({
              filename: `veyviz-attendance-${stamp}.csv`,
              mimeType: 'text/csv',
              text: attendanceCsv(
                computeAttendance(props.punches, props.shifts, {
                  utcOffsetMinutes: props.context.utcOffsetMinutes,
                }),
                props.context,
              ),
            })
          }
        />
      </Card>

      <SectionTitle>Cameras</SectionTitle>
      <Card>
        <Text style={styles.body}>
          The health of every stream with the verdict and the reason. This is the file to send
          to whoever maintains the CCTV.
        </Text>
        <Button
          label="CSV"
          onPress={() =>
            void run({
              filename: `veyviz-cameras-${stamp}.csv`,
              mimeType: 'text/csv',
              text: camerasCsv(
                rollupCameras(props.cameras, { now: props.context.generatedAt }).cameras,
                props.context,
              ),
            })
          }
        />
      </Card>
    </Screen>
  );
}

const styles = StyleSheet.create({
  body: { color: palette.textDim, fontSize: 12, lineHeight: 17 },
  caution: { color: palette.warn, fontSize: 11, lineHeight: 16, marginTop: 8 },
  row: { flexDirection: 'row' },
});
