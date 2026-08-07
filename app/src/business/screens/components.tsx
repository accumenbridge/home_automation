/**
 * The handful of pieces every Business screen is built from.
 *
 * Small, unstyled-by-props, and deliberately few. A shell with eleven card
 * variants is a shell where two screens disagree about what "confirmed" looks
 * like, and the person who notices is the customer.
 */

import React from 'react';
import { Pressable, ScrollView, StyleSheet, Text, View } from 'react-native';

import { palette } from '../ui';

export function Screen({
  title,
  subtitle,
  children,
}: {
  title: string;
  subtitle?: string;
  children?: React.ReactNode;
}): React.ReactElement {
  return (
    <View style={styles.screen}>
      <View style={styles.header}>
        <Text style={styles.headerTitle}>{title}</Text>
        {subtitle !== undefined ? <Text style={styles.headerSub}>{subtitle}</Text> : null}
      </View>
      <ScrollView contentContainerStyle={styles.scroll}>{children}</ScrollView>
    </View>
  );
}

/**
 * The stale/offline banner.
 *
 * It never replaces content. Whatever the screen already had stays underneath,
 * because an empty loss feed and an unreachable server look the same and mean
 * the opposite.
 */
export function Banner({
  tone,
  title,
  detail,
  onPress,
  actionLabel,
}: {
  tone: 'error' | 'warn' | 'info';
  title: string;
  detail?: string;
  onPress?: () => void;
  actionLabel?: string;
}): React.ReactElement {
  const colour = tone === 'error' ? palette.danger : tone === 'warn' ? palette.warn : palette.accent;
  return (
    <View style={[styles.banner, { borderLeftColor: colour }]}>
      <Text style={[styles.bannerTitle, { color: colour }]}>{title}</Text>
      {detail !== undefined ? <Text style={styles.bannerDetail}>{detail}</Text> : null}
      {onPress !== undefined ? (
        <Pressable onPress={onPress} style={styles.bannerAction} accessibilityRole="button">
          <Text style={styles.bannerActionText}>{actionLabel ?? 'Try again'}</Text>
        </Pressable>
      ) : null}
    </View>
  );
}

export function Card({
  children,
  onPress,
  accessibilityLabel,
}: {
  children: React.ReactNode;
  onPress?: () => void;
  accessibilityLabel?: string;
}): React.ReactElement {
  if (onPress === undefined) {
    return <View style={styles.card}>{children}</View>;
  }
  return (
    <Pressable
      style={styles.card}
      onPress={onPress}
      accessibilityRole="button"
      accessibilityLabel={accessibilityLabel}
    >
      {children}
    </Pressable>
  );
}

export function Pill({ label, colour }: { label: string; colour: string }): React.ReactElement {
  return (
    <View style={[styles.pill, { borderColor: colour }]}>
      <Text style={[styles.pillText, { color: colour }]}>{label}</Text>
    </View>
  );
}

export function Stat({
  label,
  value,
  caveat,
  tone,
}: {
  label: string;
  value: string;
  caveat?: string;
  tone?: string;
}): React.ReactElement {
  return (
    <View style={styles.stat}>
      <Text style={styles.statLabel}>{label}</Text>
      <Text style={[styles.statValue, tone !== undefined ? { color: tone } : null]}>{value}</Text>
      {caveat !== undefined ? <Text style={styles.statCaveat}>{caveat}</Text> : null}
    </View>
  );
}

export function StatRow({ children }: { children: React.ReactNode }): React.ReactElement {
  return <View style={styles.statRow}>{children}</View>;
}

export function SectionTitle({ children }: { children: React.ReactNode }): React.ReactElement {
  return <Text style={styles.section}>{children}</Text>;
}

export function Empty({ title, detail }: { title: string; detail: string }): React.ReactElement {
  return (
    <View style={styles.empty}>
      <Text style={styles.emptyTitle}>{title}</Text>
      <Text style={styles.emptyDetail}>{detail}</Text>
    </View>
  );
}

export function Button({
  label,
  onPress,
  tone = palette.accent,
  disabled = false,
}: {
  label: string;
  onPress: () => void;
  tone?: string;
  disabled?: boolean;
}): React.ReactElement {
  return (
    <Pressable
      accessibilityRole="button"
      accessibilityState={{ disabled }}
      disabled={disabled}
      onPress={onPress}
      style={[
        styles.button,
        { borderColor: disabled ? palette.line : tone },
        disabled ? styles.buttonDisabled : null,
      ]}
    >
      <Text style={[styles.buttonText, { color: disabled ? palette.quiet : tone }]}>{label}</Text>
    </Pressable>
  );
}

export function ChipRow({
  options,
  selected,
  onSelect,
}: {
  options: readonly { key: string; label: string }[];
  selected: string;
  onSelect: (key: string) => void;
}): React.ReactElement {
  return (
    <ScrollView horizontal showsHorizontalScrollIndicator={false} style={styles.chips}>
      {options.map((option) => {
        const active = option.key === selected;
        return (
          <Pressable
            key={option.key}
            accessibilityRole="button"
            accessibilityState={{ selected: active }}
            onPress={() => onSelect(option.key)}
            style={[styles.chip, active ? styles.chipActive : null]}
          >
            <Text style={[styles.chipText, active ? styles.chipTextActive : null]}>
              {option.label}
            </Text>
          </Pressable>
        );
      })}
    </ScrollView>
  );
}

/** A two-column key/value line. Used everywhere a detail screen lists facts. */
export function Fact({ label, value }: { label: string; value: string }): React.ReactElement {
  return (
    <View style={styles.fact}>
      <Text style={styles.factLabel}>{label}</Text>
      <Text style={styles.factValue}>{value}</Text>
    </View>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: palette.bg },
  header: {
    paddingHorizontal: 16,
    paddingTop: 20,
    paddingBottom: 10,
    borderBottomWidth: 1,
    borderBottomColor: palette.line,
  },
  headerTitle: { color: palette.text, fontSize: 22, fontWeight: '700' },
  headerSub: { color: palette.textDim, fontSize: 12, marginTop: 3 },
  scroll: { padding: 12, paddingBottom: 48 },
  banner: {
    backgroundColor: palette.surface,
    borderLeftWidth: 3,
    borderRadius: 6,
    padding: 12,
    marginBottom: 10,
  },
  bannerTitle: { fontSize: 13, fontWeight: '700' },
  bannerDetail: { color: palette.textDim, fontSize: 12, marginTop: 4, lineHeight: 17 },
  bannerAction: { marginTop: 8 },
  bannerActionText: { color: palette.accent, fontSize: 13, fontWeight: '600' },
  card: {
    backgroundColor: palette.surface,
    borderRadius: 8,
    padding: 12,
    marginBottom: 8,
    borderWidth: 1,
    borderColor: palette.line,
  },
  pill: { borderWidth: 1, borderRadius: 10, paddingHorizontal: 8, paddingVertical: 2 },
  pillText: { fontSize: 11, fontWeight: '600' },
  statRow: { flexDirection: 'row', flexWrap: 'wrap', marginBottom: 6 },
  stat: {
    backgroundColor: palette.surfaceAlt,
    borderRadius: 8,
    padding: 10,
    marginRight: 8,
    marginBottom: 8,
    minWidth: 104,
    flexGrow: 1,
  },
  statLabel: { color: palette.textDim, fontSize: 11 },
  statValue: { color: palette.text, fontSize: 19, fontWeight: '700', marginTop: 2 },
  statCaveat: { color: palette.warn, fontSize: 10, marginTop: 3 },
  section: {
    color: palette.textDim,
    fontSize: 12,
    fontWeight: '700',
    letterSpacing: 0.6,
    marginTop: 14,
    marginBottom: 6,
    textTransform: 'uppercase',
  },
  empty: { padding: 24, alignItems: 'center' },
  emptyTitle: { color: palette.text, fontSize: 15, fontWeight: '600' },
  emptyDetail: {
    color: palette.textDim,
    fontSize: 12,
    marginTop: 6,
    textAlign: 'center',
    lineHeight: 18,
  },
  button: {
    borderWidth: 1,
    borderRadius: 6,
    paddingVertical: 9,
    paddingHorizontal: 14,
    marginRight: 8,
    marginTop: 8,
  },
  buttonDisabled: { opacity: 0.6 },
  buttonText: { fontSize: 13, fontWeight: '600' },
  chips: { marginBottom: 8 },
  chip: {
    borderWidth: 1,
    borderColor: palette.line,
    borderRadius: 14,
    paddingHorizontal: 12,
    paddingVertical: 6,
    marginRight: 8,
  },
  chipActive: { borderColor: palette.accent, backgroundColor: '#132a52' },
  chipText: { color: palette.textDim, fontSize: 12 },
  chipTextActive: { color: palette.text, fontWeight: '600' },
  fact: { flexDirection: 'row', paddingVertical: 5 },
  factLabel: { color: palette.textDim, fontSize: 12, width: 132 },
  factValue: { color: palette.text, fontSize: 12, flex: 1, lineHeight: 17 },
});
