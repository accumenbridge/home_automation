/**
 * Health. The month, the appliances, and the one slider on the product.
 *
 * The dismiss dialogue has four reasons and no bare "OK". A swipe-away teaches
 * the hub nothing and the same finding returns next week; the reason is the
 * only input that lets it stop being wrong in the same way twice.
 */

import React, { useState } from 'react';
import { Modal, RefreshControl, StyleSheet, Text, View } from 'react-native';
import {
  Banner,
  Body,
  Caption,
  Card,
  Divider,
  Empty,
  Row,
  Screen,
  ScreenTitle,
  SectionTitle,
  Spacer,
  ValueText,
} from '../../components/primitives';
import { ActionButton, StepSlider } from '../../components/controls';
import { useCommandRunner } from '../../components/useCommand';
import { colour, radius, space, type } from '../../components/theme';
import { buildHealthModel, thresholdControl, type DeviationRowView } from './model';
import type { ScreenProps } from '../shell/props';

export function HealthScreen(props: ScreenProps): React.ReactElement {
  const model = buildHealthModel(props);
  const runner = useCommandRunner(props.client);
  const [dismissing, setDismissing] = useState<DeviationRowView | null>(null);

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
        <SectionTitle>{model.monthly.title}</SectionTitle>
        <Text style={styles.units}>{model.monthly.unitsLabel}</Text>
        <ValueText value={model.monthly.charge} size="title" showNote />
        <Caption>{model.monthly.previousLabel}</Caption>
        {model.monthly.omissions === null ? null : (
          <View style={styles.omissions}>
            <Text style={styles.omissionsText}>{model.monthly.omissions.text}</Text>
            <Caption>{model.monthly.omissions.why}</Caption>
          </View>
        )}
      </Card>

      <Card>
        <SectionTitle>{model.appliancesTitle}</SectionTitle>
        {model.appliances.length === 0 ? (
          <Empty>{model.appliancesEmptyText}</Empty>
        ) : (
          model.appliances.map((appliance) => (
            <View key={appliance.name} style={styles.appliance}>
              <Row>
                <Text style={styles.applianceName}>{appliance.label}</Text>
                <View style={styles.grow} />
                <Caption>{appliance.cyclesLabel}</Caption>
              </Row>
              {appliance.notWatchedText === null ? null : (
                <Caption>{appliance.notWatchedText}</Caption>
              )}
              {appliance.deviations.map((deviation) => (
                <View
                  key={`${appliance.name}:${deviation.metric}`}
                  style={[styles.deviation, deviation.flagged ? styles.deviationFlagged : null]}
                >
                  <Row>
                    <Text style={styles.metric}>{deviation.metric}</Text>
                    <View style={styles.grow} />
                    <Text style={deviation.flagged ? styles.headlineFlagged : styles.headline}>
                      {deviation.headline}
                    </Text>
                  </Row>
                  <Body muted>{deviation.shapeText}</Body>
                  <Caption>{deviation.weatherText}</Caption>
                  <Row>
                    <ValueText value={deviation.observed} />
                    <View style={styles.gap} />
                    <ValueText value={deviation.expected} />
                  </Row>
                  {deviation.dismissed ? null : (
                    <ActionButton
                      control={{
                        id: `health.dismiss.open:${appliance.name}:${deviation.metric}`,
                        label: deviation.dismissLabel,
                        // Opening the dialogue is not a command, so it is
                        // enabled offline; the four reasons inside it are the
                        // controls, and they are not.
                        enabled: true,
                        disabledReason: null,
                        command: null,
                        confirm: null,
                      }}
                      onPress={() => setDismissing(deviation)}
                    />
                  )}
                </View>
              ))}
            </View>
          ))
        )}
        <Divider />
        <Caption>{model.disclosure}</Caption>
      </Card>

      <Card>
        <SectionTitle>{model.threshold.title}</SectionTitle>
        <Text style={styles.thresholdValue}>{model.threshold.valueLabel}</Text>
        <StepSlider
          value={model.threshold.value}
          min={model.threshold.min}
          max={model.threshold.max}
          step={model.threshold.step}
          enabled={model.threshold.enabled}
          label={model.threshold.title}
          onCommit={(value) => {
            void runner.run(thresholdControl(props, value));
          }}
        />
        <Caption>{model.threshold.explain}</Caption>
        {model.threshold.disabledReason === null ? null : (
          <Caption>{model.threshold.disabledReason}</Caption>
        )}
        {runner.message === null ? null : (
          <Text style={[styles.feedback, runner.failed ? styles.feedbackFailed : null]}>
            {runner.message}
          </Text>
        )}
      </Card>

      <Modal
        visible={dismissing !== null}
        transparent
        animationType="fade"
        onRequestClose={() => setDismissing(null)}
      >
        <View style={styles.backdrop}>
          <View style={styles.dialog}>
            <Text style={styles.dialogTitle}>{dismissing?.dismissTitle ?? ''}</Text>
            <Caption>{dismissing?.dismissExplain ?? ''}</Caption>
            <Spacer size="small" />
            {(dismissing?.dismissOptions ?? []).map((option) => (
              <View key={option.reason} style={styles.dialogOption}>
                <ActionButton
                  control={option.control}
                  onPress={(view) => {
                    setDismissing(null);
                    void runner.run(view);
                  }}
                />
              </View>
            ))}
          </View>
        </View>
      </Modal>
    </Screen>
  );
}

const styles = StyleSheet.create({
  grow: { flex: 1 },
  gap: { width: space.large },
  units: { fontSize: type.display, fontWeight: '700', color: colour.text },
  omissions: {
    marginTop: space.medium,
    padding: space.medium,
    borderRadius: radius.medium,
    backgroundColor: colour.estimateWash,
  },
  omissionsText: { fontSize: type.body, color: colour.estimate, fontWeight: '600' },
  appliance: { marginBottom: space.large },
  applianceName: { fontSize: type.body, fontWeight: '700', color: colour.text },
  deviation: {
    marginTop: space.small,
    padding: space.medium,
    borderRadius: radius.medium,
    backgroundColor: colour.surfaceSunken,
  },
  deviationFlagged: { backgroundColor: colour.estimateWash },
  metric: { fontSize: type.caption, color: colour.textMuted },
  headline: { fontSize: type.body, color: colour.text },
  headlineFlagged: { fontSize: type.body, color: colour.estimate, fontWeight: '700' },
  thresholdValue: { fontSize: type.title, fontWeight: '700', color: colour.text },
  backdrop: {
    flex: 1,
    backgroundColor: 'rgba(23, 21, 18, 0.45)',
    justifyContent: 'center',
    padding: space.large,
  },
  dialog: { backgroundColor: colour.surface, borderRadius: radius.large, padding: space.large },
  dialogTitle: { fontSize: type.heading, fontWeight: '700', color: colour.text },
  dialogOption: { marginTop: space.small },
  feedback: { fontSize: type.caption, color: colour.textMuted, marginTop: space.small },
  feedbackFailed: { color: colour.safety },
});
