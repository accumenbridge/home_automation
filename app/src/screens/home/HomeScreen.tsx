/**
 * Home. Rendering only -- every decision on this screen was made in `model.ts`.
 *
 * The order is the order a person asks: what is wrong, what is this costing,
 * turn that off. Today's rupees sit at the top in the largest type on the
 * screen, and if they are an estimate they say so in the same string, because
 * a figure and its qualifier that can be laid out apart eventually are.
 */

import React from 'react';
import { RefreshControl, StyleSheet, Text, View } from 'react-native';
import {
  Banner,
  Body,
  Caption,
  Card,
  Dot,
  Empty,
  Row,
  ScreenTitle,
  SectionTitle,
  Screen,
  Spacer,
  ValueText,
} from '../../components/primitives';
import { ActionButton, ToggleTile } from '../../components/controls';
import { useCommandRunner } from '../../components/useCommand';
import { colour, space, type } from '../../components/theme';
import { buildHomeModel } from './model';
import type { ScreenProps } from '../shell/props';

export function HomeScreen(props: ScreenProps): React.ReactElement {
  const model = buildHomeModel(props);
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
        <SectionTitle>{model.today.label}</SectionTitle>
        {model.today.value === null ? (
          <Empty>{model.today.emptyText}</Empty>
        ) : (
          <ValueText value={model.today.value} size="display" showNote />
        )}
        <Spacer size="small" />
        <Row>
          <Text style={styles.cycleLabel}>{model.cycle.label}</Text>
          <View style={styles.grow} />
          <ValueText value={model.cycle.charge} size="title" />
        </Row>
        <ValueText value={model.cycle.units} />
        {model.cycle.disclosure !== null ? <Caption>{model.cycle.disclosure}</Caption> : null}
      </Card>

      <Card tone={model.attention.items.length > 0 ? 'attention' : 'plain'}>
        <SectionTitle>{model.attention.title}</SectionTitle>
        {model.attention.items.length === 0 ? (
          <Empty>{model.attention.emptyText}</Empty>
        ) : (
          model.attention.items.map((item) => (
            <View key={item.id} style={styles.alert}>
              <Row>
                <Text style={[styles.tier, tierStyle(item.tier)]}>{item.tierLabel}</Text>
                {item.money === null ? null : <ValueText value={item.money} />}
              </Row>
              <Body>{item.message}</Body>
            </View>
          ))
        )}
      </Card>

      <Card>
        <SectionTitle>{model.quick.title}</SectionTitle>
        {model.quick.toggles.length === 0 ? (
          <Empty>{model.quick.emptyText}</Empty>
        ) : (
          model.quick.toggles.map((toggle) => (
            <ToggleTile
              key={toggle.key}
              label={toggle.label}
              stateLabel={toggle.stateLabel}
              on={toggle.on}
              control={toggle.control}
              onPress={runner.run}
              detail={toggle.room}
            />
          ))
        )}
        <Spacer size="small" />
        <ActionButton control={model.allOff} onPress={runner.run} emphasis="secondary" />
        {runner.message === null ? null : (
          <Text style={[styles.feedback, runner.failed ? styles.feedbackFailed : null]}>
            {runner.message}
          </Text>
        )}
      </Card>

      <Card>
        <SectionTitle>{model.house.modeLabel}</SectionTitle>
        <Body>{model.house.bodiesLabel}</Body>
        <Body>{model.house.roomsLabel}</Body>
        <Row>
          <Text style={model.house.supplyIsInverter ? styles.supplyInverter : styles.supply}>
            {model.house.supplyLabel}
          </Text>
        </Row>
        <Body muted>{model.house.armedLabel}</Body>
        <Spacer size="small" />
        {model.house.rooms.map((room) => (
          <Row key={room.room} style={styles.roomRow}>
            <Dot tone={room.tone} />
            <Text style={styles.roomName}>{room.room}</Text>
            <View style={styles.grow} />
            <Caption>{room.label}</Caption>
          </Row>
        ))}
      </Card>
    </Screen>
  );
}

function tierStyle(tier: 'safety' | 'financial' | 'informational'): { color: string } {
  if (tier === 'safety') return { color: colour.safety };
  if (tier === 'financial') return { color: colour.money };
  return { color: colour.info };
}

const styles = StyleSheet.create({
  grow: { flex: 1 },
  cycleLabel: { fontSize: type.body, color: colour.textMuted },
  alert: { marginBottom: space.medium },
  tier: { fontSize: type.caption, fontWeight: '700', marginRight: space.small },
  supply: { fontSize: type.body, color: colour.textMuted },
  supplyInverter: { fontSize: type.body, color: colour.estimate, fontWeight: '600' },
  roomRow: { paddingVertical: space.tight },
  roomName: { fontSize: type.body, color: colour.text },
  feedback: { fontSize: type.caption, color: colour.textMuted, marginTop: space.small },
  feedbackFailed: { color: colour.safety },
});
