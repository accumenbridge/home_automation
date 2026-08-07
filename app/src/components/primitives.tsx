/**
 * The pieces every screen is built from.
 *
 * Dumb on purpose: nothing here fetches, decides or translates. A component
 * that called `st()` itself would be a component that could be given a literal
 * by mistake, so every string arrives as a prop that a screen model already
 * translated -- which is what makes the "no hardcoded strings" test in
 * `__tests__/screens.test.tsx` a check on five model files rather than on
 * thirty component files.
 *
 * The one thing they do enforce is the estimate marker: {@link ValueText} takes
 * a {@link ValueView}, and a `ValueView` cannot exist without having been
 * through `present.ts`, which is where the "(estimated)" suffix is attached.
 */

import React from 'react';
import {
  ScrollView,
  StyleSheet,
  Text,
  View,
  type RefreshControlProps,
  type ViewStyle,
} from 'react-native';
import { colour, radius, space, toneColour, type, type PresenceToneName } from './theme';
import type { ValueView } from '../screens/shell/types';

export function Screen(props: {
  children: React.ReactNode;
  refreshControl?: React.ReactElement<RefreshControlProps>;
}): React.ReactElement {
  return (
    <ScrollView
      style={styles.screen}
      contentContainerStyle={styles.screenContent}
      refreshControl={props.refreshControl}
    >
      {props.children}
    </ScrollView>
  );
}

export function Card(props: {
  children: React.ReactNode;
  tone?: 'plain' | 'attention' | 'estimate';
  style?: ViewStyle;
}): React.ReactElement {
  const tone = props.tone ?? 'plain';
  return (
    <View
      style={[
        styles.card,
        tone === 'attention' ? styles.cardAttention : null,
        tone === 'estimate' ? styles.cardEstimate : null,
        props.style,
      ]}
    >
      {props.children}
    </View>
  );
}

export function SectionTitle(props: { children: string }): React.ReactElement {
  return <Text style={styles.sectionTitle}>{props.children}</Text>;
}

export function ScreenTitle(props: { children: string }): React.ReactElement {
  return <Text style={styles.screenTitle}>{props.children}</Text>;
}

export function Body(props: { children: string; muted?: boolean }): React.ReactElement {
  return <Text style={[styles.body, props.muted ? styles.muted : null]}>{props.children}</Text>;
}

export function Caption(props: { children: string }): React.ReactElement {
  return <Text style={styles.caption}>{props.children}</Text>;
}

export function Row(props: {
  children: React.ReactNode;
  align?: 'centre' | 'top';
  style?: ViewStyle;
}): React.ReactElement {
  return (
    <View
      style={[styles.row, props.align === 'top' ? styles.rowTop : styles.rowCentre, props.style]}
    >
      {props.children}
    </View>
  );
}

export function Spacer(props: { size?: keyof typeof space }): React.ReactElement {
  return <View style={{ height: space[props.size ?? 'medium'] }} />;
}

/**
 * A figure, with its qualifier already in the text.
 *
 * `estimated` also tints it and, when `showNote` is set, prints the sentence
 * that explains what an estimate is. Two channels for one fact, because a tint
 * alone is not readable in sunlight and a suffix alone is easy to skim past.
 */
export function ValueText(props: {
  value: ValueView;
  size?: 'display' | 'title' | 'body';
  showNote?: boolean;
}): React.ReactElement {
  const size = props.size ?? 'body';
  return (
    <View>
      <Text
        style={[
          size === 'display' ? styles.display : size === 'title' ? styles.title : styles.body,
          props.value.estimated ? styles.estimated : null,
          props.value.confidence === 'unknown' ? styles.muted : null,
        ]}
      >
        {props.value.text}
      </Text>
      {props.showNote && props.value.note !== null ? <Caption>{props.value.note}</Caption> : null}
    </View>
  );
}

/** A presence dot. Always beside a word; never the only signal. */
export function Dot(props: { tone: PresenceToneName }): React.ReactElement {
  return <View style={[styles.dot, { backgroundColor: toneColour(props.tone) }]} />;
}

export function Pill(props: {
  children: React.ReactNode;
  tone?: 'plain' | 'estimate' | 'safety' | 'money' | 'info' | 'offline';
}): React.ReactElement {
  const tone = props.tone ?? 'plain';
  const wash: Record<string, string> = {
    plain: colour.surfaceSunken,
    estimate: colour.estimateWash,
    safety: colour.safetyWash,
    money: colour.moneyWash,
    info: colour.infoWash,
    offline: colour.offlineWash,
  };
  return <View style={[styles.pill, { backgroundColor: wash[tone] }]}>{props.children}</View>;
}

/** The banner under the title. Nothing at all on a healthy local link. */
export function Banner(props: {
  banner: { tone: 'offline' | 'remote'; text: string } | null;
}): React.ReactElement | null {
  if (props.banner === null) {
    return null;
  }
  return (
    <View
      style={[
        styles.banner,
        { backgroundColor: props.banner.tone === 'offline' ? colour.offlineWash : colour.infoWash },
      ]}
    >
      <Text style={styles.bannerText}>{props.banner.text}</Text>
    </View>
  );
}

export function Divider(): React.ReactElement {
  return <View style={styles.divider} />;
}

export function Empty(props: { children: string }): React.ReactElement {
  return <Text style={styles.empty}>{props.children}</Text>;
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colour.background },
  screenContent: { padding: space.large, paddingBottom: space.xlarge * 2 },
  card: {
    backgroundColor: colour.surface,
    borderRadius: radius.large,
    borderWidth: StyleSheet.hairlineWidth,
    borderColor: colour.border,
    padding: space.large,
    marginBottom: space.medium,
  },
  cardAttention: { borderColor: colour.safety, borderWidth: 1 },
  cardEstimate: { backgroundColor: colour.estimateWash, borderColor: colour.estimate },
  screenTitle: { fontSize: type.title, fontWeight: '700', color: colour.text, marginBottom: space.small },
  sectionTitle: {
    fontSize: type.heading,
    fontWeight: '600',
    color: colour.text,
    marginBottom: space.small,
  },
  display: { fontSize: type.display, fontWeight: '700', color: colour.text },
  title: { fontSize: type.title, fontWeight: '600', color: colour.text },
  body: { fontSize: type.body, color: colour.text, lineHeight: type.body * 1.4 },
  caption: { fontSize: type.caption, color: colour.textMuted, lineHeight: type.caption * 1.4 },
  muted: { color: colour.textMuted },
  estimated: { color: colour.estimate },
  row: { flexDirection: 'row' },
  rowCentre: { alignItems: 'center' },
  rowTop: { alignItems: 'flex-start' },
  dot: { width: 10, height: 10, borderRadius: radius.pill, marginRight: space.small },
  pill: {
    flexDirection: 'row',
    alignItems: 'center',
    borderRadius: radius.pill,
    paddingVertical: space.tight,
    paddingHorizontal: space.medium,
  },
  banner: { borderRadius: radius.medium, padding: space.medium, marginBottom: space.medium },
  bannerText: { fontSize: type.body, color: colour.text },
  divider: { height: StyleSheet.hairlineWidth, backgroundColor: colour.border, marginVertical: space.medium },
  empty: { fontSize: type.body, color: colour.textMuted, fontStyle: 'italic' },
});
