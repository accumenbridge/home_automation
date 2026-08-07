/**
 * Rooms. Cards, toggles, the hold pill, the AC, and the suggestion inbox.
 *
 * "Switch everything off" is pinned above the list rather than sitting at the
 * bottom of it. It is the thing somebody reaches for on the way out of the door
 * or into bed, and four rooms of scrolling between the thumb and the button is
 * four rooms of scrolling too many.
 */

import React from 'react';
import { RefreshControl, StyleSheet, Text, View } from 'react-native';
import {
  Banner,
  Body,
  Caption,
  Card,
  Divider,
  Dot,
  Empty,
  Pill,
  Row,
  Screen,
  ScreenTitle,
  SectionTitle,
  Spacer,
  ValueText,
} from '../../components/primitives';
import { ActionButton, Stepper, ToggleTile } from '../../components/controls';
import { useCommandRunner } from '../../components/useCommand';
import { colour, space, type } from '../../components/theme';
import { buildRoomsModel } from './model';
import type { ScreenProps } from '../shell/props';

export function RoomsScreen(props: ScreenProps): React.ReactElement {
  const model = buildRoomsModel(props);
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
        <ActionButton control={model.allOff} onPress={runner.run} emphasis="primary" />
        {runner.message === null ? null : (
          <Text style={[styles.feedback, runner.failed ? styles.feedbackFailed : null]}>
            {runner.message}
          </Text>
        )}
      </Card>

      {model.rooms.map((room) => (
        <Card key={room.room}>
          <Row>
            <Dot tone={room.tone} />
            <Text style={styles.roomName}>{room.room}</Text>
            <View style={styles.grow} />
            <Caption>{room.stateLabel}</Caption>
          </Row>

          {room.temperature === null && room.humidity === null ? null : (
            <Row style={styles.readings}>
              {room.temperature === null ? null : <ValueText value={room.temperature} />}
              {room.humidity === null ? null : (
                <View style={styles.humidity}>
                  <ValueText value={room.humidity} />
                </View>
              )}
            </Row>
          )}

          {room.holds.map((hold) => (
            <View key={hold.key} style={styles.hold}>
              <Pill tone="info">
                <Text style={styles.holdLabel}>{hold.label}</Text>
              </Pill>
              <Text style={styles.holdRemaining}>{hold.remainingLabel}</Text>
              <Caption>{hold.explain}</Caption>
              <Spacer size="tight" />
              <ActionButton control={hold.release} onPress={runner.run} />
            </View>
          ))}

          {room.toggles.length === 0 ? (
            <Empty>{room.togglesEmptyText}</Empty>
          ) : (
            room.toggles.map((toggle) => (
              <ToggleTile
                key={toggle.key}
                label={toggle.label}
                stateLabel={toggle.stateLabel}
                on={toggle.on}
                control={toggle.control}
                onPress={runner.run}
              />
            ))
          )}

          {room.ac === null ? null : (
            <View>
              <Divider />
              <SectionTitle>{room.ac.title}</SectionTitle>
              <Text style={styles.feelsLike}>{room.ac.feelsLikeLabel}</Text>
              <Body muted>{room.ac.indoorLabel}</Body>
              <Body>{room.ac.setpointLabel}</Body>
              {room.ac.preferredLabel === null ? null : <Caption>{room.ac.preferredLabel}</Caption>}
              <Spacer size="small" />
              <Row>
                <ActionButton control={room.ac.power} onPress={runner.run} />
                <View style={styles.grow} />
                <Stepper
                  value={room.ac.setpointLabel}
                  down={room.ac.cooler}
                  up={room.ac.warmer}
                  onPress={runner.run}
                />
              </Row>
              {room.ac.drySuggestion === null ? null : (
                <View style={styles.dry}>
                  <Body>{room.ac.drySuggestion.text}</Body>
                  <Spacer size="tight" />
                  <ActionButton control={room.ac.drySuggestion.control} onPress={runner.run} />
                </View>
              )}
              {room.ac.pendingText === null ? null : <Caption>{room.ac.pendingText}</Caption>}
              {room.ac.unverifiedText === null ? null : (
                <Text style={styles.unverified}>{room.ac.unverifiedText}</Text>
              )}
            </View>
          )}
        </Card>
      ))}

      <Card>
        <SectionTitle>{model.suggestions.title}</SectionTitle>
        {model.suggestions.cards.length === 0 ? (
          <Empty>{model.suggestions.emptyText}</Empty>
        ) : (
          model.suggestions.cards.map((card) => (
            <View key={card.id} style={styles.suggestion}>
              <Text style={styles.suggestionTitle}>{card.title}</Text>
              <Body>{card.explanation}</Body>
              <Caption>{card.evidenceLabel}</Caption>
              <Caption>{card.nothingHappensText}</Caption>
              <Spacer size="tight" />
              <Row>
                <ActionButton control={card.accept} onPress={runner.run} emphasis="primary" />
                <View style={styles.gap} />
                <ActionButton control={card.dismiss} onPress={runner.run} />
              </Row>
            </View>
          ))
        )}
      </Card>
    </Screen>
  );
}

const styles = StyleSheet.create({
  grow: { flex: 1 },
  gap: { width: space.small },
  roomName: { fontSize: type.heading, fontWeight: '700', color: colour.text },
  readings: { marginTop: space.tight },
  humidity: { marginLeft: space.large },
  hold: {
    marginVertical: space.small,
    padding: space.medium,
    borderRadius: 10,
    backgroundColor: colour.infoWash,
  },
  holdLabel: { fontSize: type.caption, fontWeight: '700', color: colour.info },
  holdRemaining: { fontSize: type.body, color: colour.text, marginTop: space.tight },
  feelsLike: { fontSize: type.title, fontWeight: '700', color: colour.estimate },
  dry: {
    marginTop: space.medium,
    padding: space.medium,
    borderRadius: 10,
    backgroundColor: colour.infoWash,
  },
  unverified: { fontSize: type.caption, color: colour.safety, marginTop: space.tight },
  suggestion: { marginBottom: space.large },
  suggestionTitle: { fontSize: type.body, fontWeight: '700', color: colour.text },
  feedback: { fontSize: type.caption, color: colour.textMuted, marginTop: space.small },
  feedbackFailed: { color: colour.safety },
});
