/**
 * The Business shell: five tabs over one store.
 *
 * Navigation is a piece of state, not a library. Five destinations and one
 * detail push do not need a navigator, and not having one keeps the shell
 * buildable and testable without a native dependency — the same reasoning that
 * put a PDF writer in `pdf.ts`.
 */

import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { Pressable, StyleSheet, Text, View } from 'react-native';

import { rollupCameras, sitesNotFullyCovered } from '../cameras';
import type { FeedFilter } from '../feed';
import type { BusinessState, BusinessStore } from '../store';
import type { ReportContext } from '../reports';
import { palette } from '../ui';
import type { Incident, PosTransaction, ReviewAction } from '../types';
import { AttendanceScreen } from './AttendanceScreen';
import { CameraHealthScreen } from './CameraHealthScreen';
import { ExportScreen, type ExportPayload } from './ExportScreen';
import { FootfallScreen } from './FootfallScreen';
import { IncidentDetailScreen } from './IncidentDetailScreen';
import { IncidentFeedScreen } from './IncidentFeedScreen';
import type { TransactionTick } from '../footfall';

export type BusinessTab = 'incidents' | 'attendance' | 'footfall' | 'cameras' | 'export';

const TABS: readonly { key: BusinessTab; label: string }[] = [
  { key: 'incidents', label: 'Incidents' },
  { key: 'attendance', label: 'Staff' },
  { key: 'footfall', label: 'Footfall' },
  { key: 'cameras', label: 'Cameras' },
  { key: 'export', label: 'Export' },
];

export interface BusinessAppProps {
  readonly store: BusinessStore;
  /** Injected clock. Screens are pure functions of it. */
  readonly now: () => number;
  readonly window: { from: number; to: number };
  readonly utcOffsetMinutes: number;
  readonly organisation: string;
  readonly actor: string;
  /** True when this phone is on the branch LAN and can fetch a clip. */
  readonly onBranchLan: boolean;
  readonly onPlayClip: ((clipId: string) => void) | null;
  readonly onShare: (payload: ExportPayload) => Promise<void> | void;
  /** Baskets, when loaded, for the detail screen and for conversion. */
  readonly transactions?: readonly PosTransaction[];
}

export function BusinessApp(props: BusinessAppProps): React.ReactElement {
  const [state, setState] = useState<BusinessState>(props.store.snapshot());
  const [tab, setTab] = useState<BusinessTab>('incidents');
  const [openIncidentId, setOpenIncidentId] = useState<string | null>(null);
  const [filter, setFilter] = useState<FeedFilter>({ sort: 'value', openOnly: true });
  const [siteFilter, setSiteFilter] = useState<string>('all');

  useEffect(() => props.store.subscribe(setState), [props.store]);

  const refresh = useCallback(() => {
    void props.store.refresh(props.window);
  }, [props.store, props.window]);

  useEffect(refresh, [refresh]);

  const now = props.now();
  const siteIds = useMemo(() => state.sites.map((site) => site.id), [state.sites]);
  const uncovered = useMemo(
    () => sitesNotFullyCovered(rollupCameras(state.cameras, { now })),
    [state.cameras, now],
  );

  const openIncident: Incident | null =
    openIncidentId === null
      ? null
      : (state.incidents.find((incident) => incident.id === openIncidentId) ?? null);

  const context: ReportContext = {
    organisation: props.organisation,
    from: props.window.from,
    to: props.window.to,
    generatedAt: now,
    utcOffsetMinutes: props.utcOffsetMinutes,
    generatedBy: props.actor,
  };

  const ticks: readonly TransactionTick[] = (props.transactions ?? []).map((txn) => ({
    at: txn.closedAt,
    rupees: txn.totalRupees,
  }));

  if (openIncident !== null) {
    const transaction =
      (props.transactions ?? []).find((txn) => txn.id === openIncident.posTransactionId) ?? null;
    return (
      <View style={styles.root}>
        <Pressable
          style={styles.back}
          accessibilityRole="button"
          onPress={() => setOpenIncidentId(null)}
        >
          <Text style={styles.backText}>‹ Back to the feed</Text>
        </Pressable>
        <IncidentDetailScreen
          incident={openIncident}
          transaction={transaction}
          actor={props.actor}
          now={now}
          clipAvailableOnLan={props.onBranchLan}
          onPlayClip={props.onPlayClip}
          onReview={(action: ReviewAction, note: string | null) => {
            void props.store.review(openIncident.id, {
              action,
              actor: props.actor,
              note,
              at: props.now(),
            });
          }}
        />
      </View>
    );
  }

  return (
    <View style={styles.root}>
      <View style={styles.body}>
        {tab === 'incidents' ? (
          <IncidentFeedScreen
            incidents={state.incidents}
            filter={filter}
            onFilterChange={setFilter}
            onOpenIncident={(incident) => setOpenIncidentId(incident.id)}
            now={now}
            loadedAt={state.loadedAt}
            error={state.error}
            pendingReviews={state.pendingReviews}
            onRefresh={refresh}
            sitesNotFullyCovered={uncovered}
          />
        ) : null}
        {tab === 'attendance' ? (
          <AttendanceScreen
            punches={state.punches}
            shifts={state.shifts}
            utcOffsetMinutes={props.utcOffsetMinutes}
            siteIds={siteIds}
            selectedSiteId={siteFilter}
            onSelectSite={setSiteFilter}
            onExport={() => setTab('export')}
          />
        ) : null}
        {tab === 'footfall' ? (
          <FootfallScreen
            crossings={state.footfall}
            transactions={ticks}
            siteIds={siteIds}
            selectedSiteId={siteFilter === 'all' ? (siteIds[0] ?? 'all') : siteFilter}
            onSelectSite={setSiteFilter}
            from={props.window.from}
            to={props.window.to}
            utcOffsetMinutes={props.utcOffsetMinutes}
          />
        ) : null}
        {tab === 'cameras' ? (
          <CameraHealthScreen
            reports={state.cameras}
            now={now}
            onExport={() => setTab('export')}
          />
        ) : null}
        {tab === 'export' ? (
          <ExportScreen
            incidents={state.incidents}
            punches={state.punches}
            shifts={state.shifts}
            cameras={state.cameras}
            filter={filter}
            context={context}
            onShare={props.onShare}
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
            onPress={() => setTab(entry.key)}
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

const styles = StyleSheet.create({
  root: { flex: 1, backgroundColor: palette.bg },
  body: { flex: 1 },
  back: {
    paddingHorizontal: 16,
    paddingTop: 14,
    paddingBottom: 4,
    backgroundColor: palette.bg,
  },
  backText: { color: palette.accent, fontSize: 14 },
  tabs: {
    flexDirection: 'row',
    borderTopWidth: 1,
    borderTopColor: palette.line,
    backgroundColor: palette.surface,
  },
  tab: { flex: 1, paddingVertical: 12, alignItems: 'center' },
  tabText: { color: palette.textDim, fontSize: 12 },
  tabTextActive: { color: palette.text, fontWeight: '700' },
});
