/**
 * Camera health, sorted worst first.
 *
 * The list is a work queue, not an inventory, and the loudest row is `blind` —
 * a stream that is up, looks fine on the NVR, and is not being analysed. That
 * is the state in which a shop believes it is covered and is not, and it is the
 * one thing this product must never let a customer believe falsely.
 */

import React, { useMemo } from 'react';
import { StyleSheet, Text, View } from 'react-native';

import { rollupCameras } from '../cameras';
import { agoLabel, palette, verdictColour, verdictLabel } from '../ui';
import type { CameraReport } from '../types';
import { Banner, Card, Empty, Pill, Screen, Stat, StatRow } from './components';

export interface CameraHealthScreenProps {
  readonly reports: readonly CameraReport[];
  readonly now: number;
  readonly onExport: () => void;
}

export function CameraHealthScreen(props: CameraHealthScreenProps): React.ReactElement {
  const rollup = useMemo(
    () => rollupCameras(props.reports, { now: props.now }),
    [props.reports, props.now],
  );

  return (
    <Screen title="Cameras" subtitle={`${rollup.cameras.length} streams`}>
      <StatRow>
        <Stat label="Watching" value={String(rollup.ok)} tone={palette.ok} />
        <Stat label="Unreliable" value={String(rollup.degraded)} tone={palette.warn} />
        <Stat label="Not analysing" value={String(rollup.blind)} tone={palette.danger} />
        <Stat label="Offline" value={String(rollup.offline)} tone={palette.danger} />
      </StatRow>

      {rollup.anyNotAnalysing ? (
        <Banner
          tone="error"
          title="Part of this estate is not being analysed"
          detail="Incident counts for the affected branches are a floor, not a measurement. Forward the reason on each row to whoever maintains the CCTV."
        />
      ) : null}

      {rollup.cameras.length === 0 ? (
        <Empty
          title="No cameras reported"
          detail="The vision box has not told the app about any stream. If cameras are installed, the box is not reachable from here."
        />
      ) : null}

      {rollup.cameras.map((camera) => (
        <Card key={`${camera.siteId}-${camera.cameraId}`}>
          <View style={styles.top}>
            <Text style={styles.name}>{camera.name}</Text>
            <Pill label={verdictLabel[camera.verdict]} colour={verdictColour[camera.verdict]} />
          </View>
          <Text style={styles.meta}>
            {camera.siteId} · last frame {agoLabel(camera.lastFrameAt, props.now)} ·{' '}
            {camera.fps === null ? 'rate not measured' : `${camera.fps.toFixed(1)} of ${camera.requiredFps} fps`}
          </Text>
          <Text style={styles.reason}>{camera.reason}</Text>
        </Card>
      ))}
    </Screen>
  );
}

const styles = StyleSheet.create({
  top: { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center' },
  name: { color: palette.text, fontSize: 13, fontWeight: '600', flex: 1, paddingRight: 8 },
  meta: { color: palette.textDim, fontSize: 11, marginTop: 6 },
  reason: { color: palette.text, fontSize: 12, marginTop: 6, lineHeight: 17 },
});
