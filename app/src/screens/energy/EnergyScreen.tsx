/**
 * Energy. The gauge, the crossing, the ranking, and -- during a cut -- the
 * inverter.
 *
 * The disclosure about the missing fixed charge is rendered directly under the
 * money, not tucked behind a tap. A projection that quietly reads low because
 * a component was left out is the failure `docs/kseb-tariff.md` calls this
 * product's most dangerous, and burying the sentence that prevents it in a
 * details sheet is the same as not writing it.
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
  Row,
  Screen,
  ScreenTitle,
  SectionTitle,
  Spacer,
  ValueText,
} from '../../components/primitives';
import { ActionButton } from '../../components/controls';
import { SlabGauge } from '../../components/gauge';
import { useCommandRunner } from '../../components/useCommand';
import { colour, space, type } from '../../components/theme';
import { buildEnergyModel } from './model';
import type { ScreenProps } from '../shell/props';

export function EnergyScreen(props: ScreenProps): React.ReactElement {
  const model = buildEnergyModel(props);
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
        <Row>
          <Caption>{model.cycleLabel}</Caption>
          <View style={styles.grow} />
          <Caption>{model.dayLabel}</Caption>
        </Row>
        <Text style={styles.units}>{model.unitsLabel}</Text>
        <Row>
          <Caption>{model.chargeLabel}</Caption>
          <View style={styles.grow} />
          <ValueText value={model.charge} size="title" />
        </Row>

        <SlabGauge gauge={model.gauge} caption={model.boundaryLine} />

        <Spacer size="small" />
        {model.projectionLines.map((line) => (
          <Body key={line}>{line}</Body>
        ))}

        {model.omissions === null ? null : (
          <View style={styles.omissions}>
            <Text style={styles.omissionsText}>{model.omissions.text}</Text>
            <Caption>{model.omissions.why}</Caption>
          </View>
        )}

        <Divider />
        <Caption>{model.orderLine}</Caption>
        {model.unverifiedLine === null ? null : <Caption>{model.unverifiedLine}</Caption>}
      </Card>

      {model.crossing === null ? null : (
        <Card tone={model.crossing.willCross ? 'attention' : 'plain'}>
          <SectionTitle>{model.crossing.headline}</SectionTitle>
          <ValueText value={model.crossing.cost} size="display" showNote />
          <Body>{model.crossing.explanation}</Body>
          {model.crossing.rateLine === null ? null : <Body muted>{model.crossing.rateLine}</Body>}
        </Card>
      )}

      <Card>
        <SectionTitle>{model.circuitsTitle}</SectionTitle>
        {model.circuits.length === 0 ? (
          <Empty>{model.circuitsEmptyText}</Empty>
        ) : (
          model.circuits.map((circuit) => (
            <Row key={circuit.name} style={styles.circuitRow}>
              <Text style={styles.rank}>{circuit.rank}</Text>
              <View style={styles.grow}>
                <Text style={styles.circuitName}>{circuit.name}</Text>
                <Caption>{circuit.shareLabel}</Caption>
              </View>
              <View style={styles.right}>
                <ValueText value={circuit.cost} />
                <ValueText value={circuit.energy} />
              </View>
            </Row>
          ))
        )}
        <Caption>{model.circuitsNote}</Caption>
      </Card>

      {model.inverter === null ? null : (
        <Card tone="estimate">
          <SectionTitle>{model.inverter.title}</SectionTitle>
          <Body>{model.inverter.reason}</Body>
          <Text style={styles.runtime}>{model.inverter.runtimeLabel}</Text>
          {model.inverter.overloadedText === null ? null : (
            <Text style={styles.overloaded}>{model.inverter.overloadedText}</Text>
          )}
          {model.inverter.disclosure.length === 0 ? null : (
            <Caption>{model.inverter.disclosure}</Caption>
          )}

          <Divider />
          <SectionTitle>{model.inverter.shedTitle}</SectionTitle>
          {model.inverter.shed.length === 0 ? (
            <Empty>{model.inverter.shedEmptyText}</Empty>
          ) : (
            model.inverter.shed.map((row) => (
              <View key={row.control.id} style={styles.shedRow}>
                <Row>
                  <Text style={styles.rank}>{row.rank}</Text>
                  <View style={styles.grow}>
                    <Text style={styles.circuitName}>{row.label}</Text>
                    <ValueText value={row.watts} />
                    {row.gainLabel === null ? null : <Caption>{row.gainLabel}</Caption>}
                    {row.afterLabel === null ? null : <Caption>{row.afterLabel}</Caption>}
                    <Caption>{row.reason}</Caption>
                  </View>
                  <ActionButton control={row.control} onPress={runner.run} />
                </Row>
              </View>
            ))
          )}
          <Caption>{model.inverter.advisoryText}</Caption>
          {runner.message === null ? null : (
            <Text style={[styles.feedback, runner.failed ? styles.feedbackFailed : null]}>
              {runner.message}
            </Text>
          )}
        </Card>
      )}
    </Screen>
  );
}

const styles = StyleSheet.create({
  grow: { flex: 1 },
  right: { alignItems: 'flex-end' },
  units: { fontSize: type.display, fontWeight: '700', color: colour.text, marginVertical: space.tight },
  omissions: {
    marginTop: space.medium,
    padding: space.medium,
    borderRadius: 10,
    backgroundColor: colour.estimateWash,
  },
  omissionsText: { fontSize: type.body, color: colour.estimate, fontWeight: '600' },
  circuitRow: { paddingVertical: space.small },
  rank: { fontSize: type.body, fontWeight: '700', color: colour.textMuted, width: 24 },
  circuitName: { fontSize: type.body, color: colour.text, fontWeight: '600' },
  runtime: { fontSize: type.title, fontWeight: '700', color: colour.estimate, marginVertical: space.small },
  overloaded: { fontSize: type.body, fontWeight: '700', color: colour.safety },
  shedRow: { paddingVertical: space.small },
  feedback: { fontSize: type.caption, color: colour.textMuted, marginTop: space.small },
  feedbackFailed: { color: colour.safety },
});
