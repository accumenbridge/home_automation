/**
 * The multi-site incident feed. The screen the product is bought for.
 *
 * Layout order is the order a chain owner reads in: how much is at stake, then
 * which branch, then which incident. Filters are chips rather than a modal
 * because a filter behind a modal is a filter nobody uses, and an unfiltered
 * loss feed on a six-shop chain is unreadable by Wednesday.
 */

import React, { useMemo } from 'react';
import { StyleSheet, Text, View } from 'react-native';

import { formatRupees } from '../../i18n';
import { buildFeed, siteExposure, type FeedFilter, type FeedSort } from '../feed';
import { isOpen } from '../review';
import {
  agoLabel,
  countsLabel,
  incidentValueLabel,
  palette,
  statusColour,
  statusLabel,
} from '../ui';
import type { Incident } from '../types';
import { Banner, Card, ChipRow, Empty, Pill, Screen, Stat, StatRow } from './components';

export interface IncidentFeedScreenProps {
  readonly incidents: readonly Incident[];
  readonly filter: FeedFilter;
  readonly onFilterChange: (filter: FeedFilter) => void;
  readonly onOpenIncident: (incident: Incident) => void;
  readonly now: number;
  readonly loadedAt: number | null;
  readonly error: string | null;
  readonly pendingReviews: number;
  readonly onRefresh: () => void;
  /** Sites whose cameras are not all analysing. Their counts are caveated. */
  readonly sitesNotFullyCovered: readonly string[];
}

const SORTS: readonly { key: FeedSort; label: string }[] = [
  { key: 'value', label: 'Biggest first' },
  { key: 'newest', label: 'Newest first' },
  { key: 'confidence', label: 'Clearest view' },
];

export function IncidentFeedScreen(props: IncidentFeedScreenProps): React.ReactElement {
  const feed = useMemo(() => buildFeed(props.incidents, props.filter), [props.incidents, props.filter]);
  const exposure = useMemo(() => siteExposure(feed), [feed]);
  const uncovered = new Set(props.sitesNotFullyCovered);

  return (
    <Screen
      title="Incidents"
      subtitle={
        props.loadedAt === null
          ? 'Not loaded yet'
          : `As of ${agoLabel(props.loadedAt, props.now)}`
      }
    >
      {props.error !== null ? (
        <Banner
          tone="error"
          title="Could not reach the server"
          detail={`${props.error}. What you see below is the last data this phone received; it is not live.`}
          onPress={props.onRefresh}
        />
      ) : null}

      {props.pendingReviews > 0 ? (
        <Banner
          tone="warn"
          title={`${props.pendingReviews} decision(s) not yet saved to the server`}
          detail="They are held on this phone and will be sent when the connection comes back. Nothing is lost."
        />
      ) : null}

      <StatRow>
        <Stat label="At risk" value={formatRupees(feed.exposureRupees)} />
        <Stat
          label="Confirmed"
          value={formatRupees(feed.confirmedRupees)}
          tone={palette.accent}
        />
        <Stat
          label="Needs a look"
          value={String(feed.openCount)}
          tone={feed.openCount > 0 ? palette.danger : palette.ok}
        />
        <Stat
          label="Incidents"
          value={String(feed.total)}
          caveat={feed.unpricedCount > 0 ? `${feed.unpricedCount} not priced` : undefined}
        />
      </StatRow>

      <ChipRow
        options={SORTS.map((sort) => ({ key: sort.key, label: sort.label }))}
        selected={props.filter.sort ?? 'value'}
        onSelect={(key) => props.onFilterChange({ ...props.filter, sort: key as FeedSort })}
      />
      <ChipRow
        options={[
          { key: 'open', label: 'Open only' },
          { key: 'all', label: 'Everything' },
        ]}
        selected={props.filter.openOnly === true ? 'open' : 'all'}
        onSelect={(key) => props.onFilterChange({ ...props.filter, openOnly: key === 'open' })}
      />

      {feed.groups.length === 0 ? (
        <Empty
          title="Nothing matches"
          detail={
            props.loadedAt === null
              ? 'This phone has not managed to load the feed yet. Pull to refresh.'
              : 'No incident in this window matches the filters above. Widen them before concluding the tills are clean.'
          }
        />
      ) : null}

      {feed.groups.map((group) => (
        <View key={group.siteId}>
          <View style={styles.groupHeader}>
            <Text style={styles.groupName}>{group.siteName}</Text>
            <Text style={styles.groupTotal}>
              {formatRupees(group.exposureRupees)} · {group.openCount} open
            </Text>
          </View>
          {uncovered.has(group.siteId) ? (
            <Banner
              tone="warn"
              title="Not every camera at this branch is analysing"
              detail="A low incident count here does not mean a clean branch. Check Cameras."
            />
          ) : null}
          {group.incidents.map((incident) => (
            <IncidentRow
              key={incident.id}
              incident={incident}
              now={props.now}
              onPress={() => props.onOpenIncident(incident)}
            />
          ))}
        </View>
      ))}

      {exposure.length > 1 ? (
        <View style={styles.shareBlock}>
          <Text style={styles.shareTitle}>Share of the total</Text>
          {exposure.map((row) => (
            <View key={row.siteId} style={styles.shareRow}>
              <Text style={styles.shareName}>{row.siteName}</Text>
              <View style={styles.barTrack}>
                <View style={[styles.barFill, { flex: Math.max(0.01, row.share) }]} />
                <View style={{ flex: Math.max(0.01, 1 - row.share) }} />
              </View>
              <Text style={styles.sharePercent}>{Math.round(row.share * 100)}%</Text>
            </View>
          ))}
        </View>
      ) : null}
    </Screen>
  );
}

function IncidentRow({
  incident,
  now,
  onPress,
}: {
  incident: Incident;
  now: number;
  onPress: () => void;
}): React.ReactElement {
  return (
    <Card onPress={onPress} accessibilityLabel={`Incident at ${incident.tillId}`}>
      <View style={styles.rowTop}>
        <Text style={styles.rowValue}>{incidentValueLabel(incident)}</Text>
        <Pill label={statusLabel[incident.status]} colour={statusColour[incident.status]} />
      </View>
      <Text style={styles.rowCounts}>{countsLabel(incident)}</Text>
      <Text style={styles.rowMeta}>
        {incident.tillId}
        {incident.cashierName !== null ? ` · ${incident.cashierName}` : ''} ·{' '}
        {agoLabel(incident.at, now)}
      </Text>
      {incident.rupees === null ? (
        <Text style={styles.rowWarn}>
          No POS prices covered this basket, so no rupee figure is shown. This is not a
          zero-value incident.
        </Text>
      ) : null}
      {isOpen(incident) ? null : (
        <Text style={styles.rowDecided}>
          {incident.review[incident.review.length - 1]?.actor ?? 'someone'} decided this
        </Text>
      )}
    </Card>
  );
}

const styles = StyleSheet.create({
  groupHeader: {
    flexDirection: 'row',
    justifyContent: 'space-between',
    alignItems: 'flex-end',
    marginTop: 14,
    marginBottom: 6,
  },
  groupName: { color: palette.text, fontSize: 15, fontWeight: '700' },
  groupTotal: { color: palette.textDim, fontSize: 12 },
  rowTop: { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center' },
  rowValue: { color: palette.text, fontSize: 17, fontWeight: '700' },
  rowCounts: { color: palette.textDim, fontSize: 12, marginTop: 5 },
  rowMeta: { color: palette.quiet, fontSize: 11, marginTop: 3 },
  rowWarn: { color: palette.warn, fontSize: 11, marginTop: 6, lineHeight: 16 },
  rowDecided: { color: palette.quiet, fontSize: 11, marginTop: 6, fontStyle: 'italic' },
  shareBlock: { marginTop: 18 },
  shareTitle: { color: palette.textDim, fontSize: 12, fontWeight: '700', marginBottom: 8 },
  shareRow: { flexDirection: 'row', alignItems: 'center', marginBottom: 6 },
  shareName: { color: palette.text, fontSize: 12, width: 110 },
  barTrack: { flexDirection: 'row', flex: 1, height: 8, backgroundColor: palette.surfaceAlt, borderRadius: 4, overflow: 'hidden' },
  barFill: { backgroundColor: palette.danger },
  sharePercent: { color: palette.textDim, fontSize: 11, width: 42, textAlign: 'right' },
});
