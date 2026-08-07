/**
 * Guardian. The screen somebody reads from another country.
 *
 * Every list here is evidence rather than status: a visit with the fob's name
 * and whether a sensor agreed, a leak with whether the valve was shut, a photo
 * with the time it was taken or nothing at all where there is no time to show.
 * The main valve is the only destructive control in the app, and it is the only
 * one that always carries a confirmation with the physical consequence written
 * out.
 */

import React from 'react';
import { RefreshControl, StyleSheet, Text, View } from 'react-native';
import {
  Banner,
  Body,
  Caption,
  Card,
  Divider,
  Empty,
  Pill,
  Row,
  Screen,
  ScreenTitle,
  SectionTitle,
  Spacer,
  ValueText,
} from '../../components/primitives';
import { ActionButton } from '../../components/controls';
import { useCommandRunner } from '../../components/useCommand';
import { colour, radius, space, type } from '../../components/theme';
import { buildGuardianModel } from './model';
import type { ScreenProps } from '../shell/props';

export function GuardianScreen(props: ScreenProps): React.ReactElement {
  const model = buildGuardianModel(props);
  const runner = useCommandRunner(props.client);

  return (
    <Screen
      refreshControl={
        props.onRefresh === undefined ? undefined : (
          <RefreshControl refreshing={props.refreshing === true} onRefresh={props.onRefresh} />
        )
      }
    >
      <ScreenTitle>{model.title}</ScreenTitle>
      <Banner banner={model.banner} />

      <Card>
        <Text style={styles.vacancy}>{model.vacancy.headline}</Text>
        <Body muted>{model.vacancy.modeLabel}</Body>
        <Body>{model.vacancy.watchingText}</Body>
      </Card>

      <Card>
        <SectionTitle>{model.humidity.title}</SectionTitle>
        {model.humidity.rows.length === 0 ? (
          <Empty>{model.humidity.emptyText}</Empty>
        ) : (
          model.humidity.rows.map((row) => (
            <Row key={row.room} style={styles.line}>
              <Text style={styles.room}>{row.room}</Text>
              <View style={styles.grow} />
              <ValueText value={row.value} />
            </Row>
          ))
        )}

        <Divider />
        <SectionTitle>{model.dry.title}</SectionTitle>
        {model.dry.rows.length === 0 ? (
          <Empty>{model.dry.emptyText}</Empty>
        ) : (
          model.dry.rows.map((row, index) => (
            <View key={`${row.room}:${index}`} style={styles.line}>
              <Row>
                {row.running ? (
                  <Pill tone="info">
                    <Text style={styles.runningLabel}>{row.whenLabel}</Text>
                  </Pill>
                ) : (
                  <Text style={styles.entry}>{row.whenLabel}</Text>
                )}
              </Row>
              <Caption>{row.changeLabel}</Caption>
              {row.why.length === 0 ? null : <Caption>{row.why}</Caption>}
            </View>
          ))
        )}
      </Card>

      <Card>
        <SectionTitle>{model.visits.title}</SectionTitle>
        {model.visits.rows.length === 0 ? (
          <Empty>{model.visits.emptyText}</Empty>
        ) : (
          model.visits.rows.map((visit, index) => (
            <View key={`${visit.who}:${index}`} style={styles.visit}>
              <Text style={styles.entry}>{visit.whenLabel}</Text>
              <Caption>{visit.durationLabel}</Caption>
              <Text style={visit.corroborated ? styles.agreed : styles.disagreed}>
                {visit.corroborationLabel}
              </Text>
              <Caption>{visit.photosLabel}</Caption>
              {visit.photos.map((photo) => (
                <Row key={photo.ref} style={styles.photo}>
                  <View style={styles.photoThumb} />
                  <View style={styles.grow}>
                    <Caption>{photo.takenLabel}</Caption>
                  </View>
                </Row>
              ))}
            </View>
          ))
        )}
      </Card>

      <Card tone={model.leaks.rows.length > 0 ? 'attention' : 'plain'}>
        <SectionTitle>{model.leaks.title}</SectionTitle>
        {model.leaks.rows.length === 0 ? (
          <Empty>{model.leaks.dryText}</Empty>
        ) : (
          model.leaks.rows.map((leak, index) => (
            <View key={`${leak.sensor}:${index}`} style={styles.line}>
              <Text style={styles.leak}>{leak.entryLabel}</Text>
              <Caption>{leak.mainLabel}</Caption>
            </View>
          ))
        )}
        <Spacer size="small" />
        <Row>
          <Text style={styles.valveState}>{model.leaks.valveStateLabel}</Text>
          <View style={styles.grow} />
        </Row>
        <Spacer size="tight" />
        <ActionButton control={model.leaks.valve} onPress={runner.run} emphasis="danger" />
        {runner.message === null ? null : (
          <Text style={[styles.feedback, runner.failed ? styles.feedbackFailed : null]}>
            {runner.message}
          </Text>
        )}
      </Card>

      <Card>
        <SectionTitle>{model.simulation.title}</SectionTitle>
        {model.simulation.rows.length === 0 ? (
          <Empty>{model.simulation.emptyText}</Empty>
        ) : (
          model.simulation.rows.map((row) => (
            <View key={row.target} style={styles.line}>
              <Text style={styles.entry}>{row.stateLabel}</Text>
              <Caption>{row.planLabel}</Caption>
              <Caption>{row.learnedLabel}</Caption>
            </View>
          ))
        )}
      </Card>
    </Screen>
  );
}

const styles = StyleSheet.create({
  grow: { flex: 1 },
  vacancy: { fontSize: type.title, fontWeight: '700', color: colour.text },
  line: { paddingVertical: space.tight },
  room: { fontSize: type.body, color: colour.text },
  entry: { fontSize: type.body, color: colour.text },
  runningLabel: { fontSize: type.caption, fontWeight: '700', color: colour.info },
  visit: { paddingVertical: space.small },
  agreed: { fontSize: type.caption, color: colour.on },
  disagreed: { fontSize: type.caption, color: colour.safety, fontWeight: '700' },
  photo: { paddingVertical: space.tight },
  photoThumb: {
    width: 40,
    height: 40,
    borderRadius: radius.small,
    backgroundColor: colour.surfaceSunken,
    marginRight: space.small,
  },
  leak: { fontSize: type.body, color: colour.safety, fontWeight: '600' },
  valveState: { fontSize: type.body, fontWeight: '700', color: colour.text },
  feedback: { fontSize: type.caption, color: colour.textMuted, marginTop: space.small },
  feedbackFailed: { color: colour.safety },
});
