/**
 * Attendance.
 *
 * The design rule here is one line long: a missing punch shows as "no hours",
 * in amber, with the reason — never as `0.00`. This column gets multiplied by a
 * wage, and a guessed shift length is a guessed pay slip.
 */

import React, { useMemo } from 'react';
import { StyleSheet, Text, View } from 'react-native';

import { computeAttendance, summariseAttendance } from '../attendance';
import { palette } from '../ui';
import type { AttendanceDay, AttendancePunch, AttendanceStatus, Shift } from '../types';
import { Banner, Card, ChipRow, Empty, Screen, SectionTitle, Stat, StatRow } from './components';

export interface AttendanceScreenProps {
  readonly punches: readonly AttendancePunch[];
  readonly shifts: readonly Shift[];
  readonly utcOffsetMinutes: number;
  readonly siteIds: readonly string[];
  readonly selectedSiteId: string;
  readonly onSelectSite: (siteId: string) => void;
  readonly onExport: () => void;
}

const STATUS_COLOUR: Readonly<Record<AttendanceStatus, string>> = {
  present: palette.ok,
  late: palette.warn,
  absent: palette.danger,
  incomplete: palette.warn,
};

export function AttendanceScreen(props: AttendanceScreenProps): React.ReactElement {
  const days = useMemo(
    () =>
      computeAttendance(props.punches, props.shifts, {
        utcOffsetMinutes: props.utcOffsetMinutes,
      }).filter(
        (day) => props.selectedSiteId === 'all' || day.siteId === props.selectedSiteId,
      ),
    [props.punches, props.shifts, props.utcOffsetMinutes, props.selectedSiteId],
  );
  const summary = useMemo(() => summariseAttendance(days), [days]);
  const incomplete = days.filter((day) => day.hours === null && day.status !== 'absent').length;

  return (
    <Screen title="Attendance" subtitle={`${days.length} day-rows`}>
      <ChipRow
        options={[
          { key: 'all', label: 'All sites' },
          ...props.siteIds.map((siteId) => ({ key: siteId, label: siteId })),
        ]}
        selected={props.selectedSiteId}
        onSelect={props.onSelectSite}
      />

      <StatRow>
        <Stat label="Present" value={String(days.filter((d) => d.status === 'present').length)} />
        <Stat
          label="Late"
          value={String(days.filter((d) => d.status === 'late').length)}
          tone={palette.warn}
        />
        <Stat
          label="Absent"
          value={String(days.filter((d) => d.status === 'absent').length)}
          tone={palette.danger}
        />
        <Stat
          label="No hours"
          value={String(incomplete)}
          tone={incomplete > 0 ? palette.warn : undefined}
          caveat={incomplete > 0 ? 'a punch is missing' : undefined}
        />
      </StatRow>

      {incomplete > 0 ? (
        <Banner
          tone="warn"
          title={`${incomplete} day(s) have no hours figure`}
          detail="A punch is missing on those days. No hours are shown rather than a guess, because this column is multiplied by a wage."
        />
      ) : null}

      {days.length === 0 ? (
        <Empty
          title="No punches in this window"
          detail="Either nobody clocked in, or the badge reader is not reporting. Check the site's device health before assuming the first."
        />
      ) : null}

      <SectionTitle>By person</SectionTitle>
      {summary.map((row) => (
        <Card key={`${row.siteId}-${row.staffId}`}>
          <View style={styles.top}>
            <Text style={styles.name}>{row.staffName}</Text>
            <Text style={styles.hours}>{row.hours.toFixed(2)} h</Text>
          </View>
          <Text style={styles.meta}>
            {row.daysPresent} present · {row.daysLate} late · {row.daysAbsent} absent
            {row.hoursMissingDays > 0
              ? ` · ${row.hoursMissingDays} day(s) excluded from the hours total`
              : ''}
          </Text>
        </Card>
      ))}

      <SectionTitle>Day by day</SectionTitle>
      {days.map((day) => (
        <DayRow key={`${day.date}-${day.siteId}-${day.staffId}`} day={day} offset={props.utcOffsetMinutes} />
      ))}
    </Screen>
  );
}

function DayRow({ day, offset }: { day: AttendanceDay; offset: number }): React.ReactElement {
  const clock = (epochMs: number | null): string => {
    if (epochMs === null) {
      return '—';
    }
    const shifted = new Date(epochMs + offset * 60_000);
    return `${String(shifted.getUTCHours()).padStart(2, '0')}:${String(
      shifted.getUTCMinutes(),
    ).padStart(2, '0')}`;
  };
  return (
    <Card>
      <View style={styles.top}>
        <Text style={styles.name}>
          {day.staffName} · {day.date}
        </Text>
        <Text style={[styles.status, { color: STATUS_COLOUR[day.status] }]}>{day.status}</Text>
      </View>
      <Text style={styles.meta}>
        In {clock(day.firstIn)} · Out {clock(day.lastOut)} ·{' '}
        {day.hours === null ? 'hours not computable' : `${day.hours.toFixed(2)} h`}
      </Text>
      {day.note !== null ? <Text style={styles.note}>{day.note}</Text> : null}
    </Card>
  );
}

const styles = StyleSheet.create({
  top: { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center' },
  name: { color: palette.text, fontSize: 13, fontWeight: '600', flex: 1, paddingRight: 8 },
  hours: { color: palette.text, fontSize: 14, fontWeight: '700' },
  status: { fontSize: 11, fontWeight: '700' },
  meta: { color: palette.textDim, fontSize: 11, marginTop: 5 },
  note: { color: palette.warn, fontSize: 11, marginTop: 4, lineHeight: 16 },
});
