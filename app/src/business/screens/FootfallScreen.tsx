/**
 * Footfall and conversion.
 *
 * The bars are entries per bucket; the number a shop owner is actually here for
 * is the conversion line under each one. A bucket where nobody was counted in
 * shows "—", not "0%": dividing by a door camera that missed everyone produces
 * a number that looks like a catastrophic afternoon and was a wiring fault.
 */

import React, { useMemo } from 'react';
import { StyleSheet, Text, View } from 'react-native';

import { formatRupees } from '../../i18n';
import { bucketFootfall, conversion, overallConversion, HOUR_MS, type TransactionTick } from '../footfall';
import { palette } from '../ui';
import type { FootfallCrossing } from '../types';
import { Banner, Card, ChipRow, Empty, Screen, SectionTitle, Stat, StatRow } from './components';

export interface FootfallScreenProps {
  readonly crossings: readonly FootfallCrossing[];
  readonly transactions: readonly TransactionTick[];
  readonly siteIds: readonly string[];
  readonly selectedSiteId: string;
  readonly onSelectSite: (siteId: string) => void;
  readonly from: number;
  readonly to: number;
  readonly utcOffsetMinutes: number;
}

export function FootfallScreen(props: FootfallScreenProps): React.ReactElement {
  const series = useMemo(
    () =>
      bucketFootfall(props.selectedSiteId, props.crossings, {
        bucketMs: HOUR_MS,
        from: props.from,
        to: props.to,
      }),
    [props.crossings, props.selectedSiteId, props.from, props.to],
  );
  const rows = useMemo(() => conversion(series, props.transactions), [series, props.transactions]);
  const overall = useMemo(
    () => overallConversion(series, props.transactions),
    [series, props.transactions],
  );
  const busiest = series.buckets.reduce((most, bucket) => Math.max(most, bucket.entered), 0);

  const clock = (epochMs: number): string => {
    const shifted = new Date(epochMs + props.utcOffsetMinutes * 60_000);
    return `${String(shifted.getUTCHours()).padStart(2, '0')}:00`;
  };

  return (
    <Screen title="Footfall" subtitle={props.selectedSiteId}>
      <ChipRow
        options={props.siteIds.map((siteId) => ({ key: siteId, label: siteId }))}
        selected={props.selectedSiteId}
        onSelect={props.onSelectSite}
      />

      <StatRow>
        <Stat label="Came in" value={String(series.entered)} />
        <Stat label="Left" value={String(series.exited)} />
        <Stat label="Baskets" value={String(overall.transactions)} />
        <Stat
          label="Conversion"
          value={overall.rate === null ? '—' : `${Math.round(overall.rate * 100)}%`}
          caveat={overall.rate === null ? 'nobody was counted in' : undefined}
        />
      </StatRow>

      {series.occupancyClamped > 0 ? (
        <Banner
          tone="warn"
          title="The door count does not balance"
          detail={`Running occupancy would have gone negative in ${series.occupancyClamped} hour(s): more people were counted leaving than entering. The entrance camera is missing entries — treat the conversion figures as a floor, not a measurement.`}
        />
      ) : null}

      {series.entered === 0 && series.exited === 0 ? (
        <Empty
          title="Nobody was counted"
          detail="No crossings at all in this window. That is either a closed shop or a stopped camera, and the Cameras tab tells you which."
        />
      ) : null}

      <SectionTitle>Hour by hour</SectionTitle>
      {series.buckets.map((bucket, index) => {
        const row = rows[index];
        return (
          <Card key={bucket.startedAt}>
            <View style={styles.top}>
              <Text style={styles.hour}>{clock(bucket.startedAt)}</Text>
              <Text style={styles.count}>{bucket.entered} in</Text>
            </View>
            <View style={styles.track}>
              <View
                style={[
                  styles.fill,
                  { flex: busiest === 0 ? 0.001 : Math.max(0.001, bucket.entered / busiest) },
                ]}
              />
              <View style={{ flex: busiest === 0 ? 1 : Math.max(0.001, 1 - bucket.entered / busiest) }} />
            </View>
            <Text style={styles.meta}>
              {row?.transactions ?? 0} baskets ·{' '}
              {row?.rate === null || row === undefined
                ? 'conversion not computable'
                : `${Math.round(row.rate * 100)}% conversion`}
              {row?.rupees !== null && row?.rupees !== undefined
                ? ` · ${formatRupees(row.rupees)}`
                : ''}
            </Text>
          </Card>
        );
      })}
    </Screen>
  );
}

const styles = StyleSheet.create({
  top: { flexDirection: 'row', justifyContent: 'space-between' },
  hour: { color: palette.text, fontSize: 13, fontWeight: '600' },
  count: { color: palette.textDim, fontSize: 12 },
  track: {
    flexDirection: 'row',
    height: 6,
    backgroundColor: palette.surfaceAlt,
    borderRadius: 3,
    overflow: 'hidden',
    marginTop: 8,
  },
  fill: { backgroundColor: palette.accent },
  meta: { color: palette.textDim, fontSize: 11, marginTop: 6 },
});
