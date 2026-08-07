/**
 * Installer-mode building blocks.
 *
 * Bigger touch targets and bigger type than the Business shell, for the same
 * reason the palette is light: the person using this is outdoors, wearing
 * gloves half the time, and is not going to squint.
 */

import React from 'react';
import { Pressable, ScrollView, StyleSheet, Text, TextInput, View } from 'react-native';

import { palette } from '../ui';

export function Screen({
  title,
  step,
  children,
  banner,
}: {
  title: string;
  step?: string;
  banner?: React.ReactNode;
  children?: React.ReactNode;
}): React.ReactElement {
  return (
    <View style={styles.screen}>
      <View style={styles.header}>
        {step !== undefined ? <Text style={styles.step}>{step}</Text> : null}
        <Text style={styles.title}>{title}</Text>
      </View>
      {banner}
      <ScrollView contentContainerStyle={styles.scroll}>{children}</ScrollView>
    </View>
  );
}

export function Notice({
  tone,
  title,
  detail,
}: {
  tone: 'ok' | 'warn' | 'error';
  title: string;
  detail?: string;
}): React.ReactElement {
  const colour = tone === 'ok' ? palette.ok : tone === 'warn' ? palette.warn : palette.danger;
  return (
    <View style={[styles.notice, { borderLeftColor: colour }]}>
      <Text style={[styles.noticeTitle, { color: colour }]}>{title}</Text>
      {detail !== undefined ? <Text style={styles.noticeDetail}>{detail}</Text> : null}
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

export function BigButton({
  label,
  onPress,
  tone = palette.accent,
  disabled = false,
  detail,
}: {
  label: string;
  onPress: () => void;
  tone?: string;
  disabled?: boolean;
  detail?: string;
}): React.ReactElement {
  return (
    <Pressable
      accessibilityRole="button"
      accessibilityState={{ disabled }}
      disabled={disabled}
      onPress={onPress}
      style={[
        styles.big,
        { backgroundColor: disabled ? palette.line : tone },
      ]}
    >
      <Text style={styles.bigText}>{label}</Text>
      {detail !== undefined ? <Text style={styles.bigDetail}>{detail}</Text> : null}
    </Pressable>
  );
}

export function Field({
  label,
  value,
  onChange,
  placeholder,
  hint,
  keyboardNumeric = false,
}: {
  label: string;
  value: string;
  onChange: (text: string) => void;
  placeholder?: string;
  hint?: string;
  keyboardNumeric?: boolean;
}): React.ReactElement {
  return (
    <View style={styles.field}>
      <Text style={styles.fieldLabel}>{label}</Text>
      <TextInput
        style={styles.input}
        value={value}
        onChangeText={onChange}
        placeholder={placeholder}
        placeholderTextColor={palette.quiet}
        keyboardType={keyboardNumeric ? 'numeric' : 'default'}
        accessibilityLabel={label}
      />
      {hint !== undefined ? <Text style={styles.hint}>{hint}</Text> : null}
    </View>
  );
}

export function Choice({
  label,
  options,
  value,
  onChange,
  hint,
}: {
  label: string;
  options: readonly { key: string; label: string }[];
  value: string | null;
  onChange: (key: string) => void;
  hint?: string;
}): React.ReactElement {
  return (
    <View style={styles.field}>
      <Text style={styles.fieldLabel}>{label}</Text>
      <View style={styles.choiceRow}>
        {options.map((option) => {
          const active = option.key === value;
          return (
            <Pressable
              key={option.key}
              accessibilityRole="radio"
              accessibilityState={{ selected: active }}
              onPress={() => onChange(option.key)}
              style={[styles.choice, active ? styles.choiceActive : null]}
            >
              <Text style={[styles.choiceText, active ? styles.choiceTextActive : null]}>
                {option.label}
              </Text>
            </Pressable>
          );
        })}
      </View>
      {hint !== undefined ? <Text style={styles.hint}>{hint}</Text> : null}
    </View>
  );
}

export function CheckRow({
  label,
  detail,
  checked,
  onToggle,
  tone,
  trailing,
}: {
  label: string;
  detail?: string;
  checked: boolean;
  onToggle: () => void;
  tone?: string;
  trailing?: React.ReactNode;
}): React.ReactElement {
  return (
    <Pressable
      accessibilityRole="checkbox"
      accessibilityState={{ checked }}
      onPress={onToggle}
      style={styles.checkRow}
    >
      <View style={[styles.box, checked ? { backgroundColor: tone ?? palette.ok, borderColor: tone ?? palette.ok } : null]}>
        <Text style={styles.boxMark}>{checked ? '✓' : ''}</Text>
      </View>
      <View style={styles.checkBody}>
        <Text style={styles.checkLabel}>{label}</Text>
        {detail !== undefined ? <Text style={styles.checkDetail}>{detail}</Text> : null}
        {trailing}
      </View>
    </Pressable>
  );
}

export function SectionTitle({ children }: { children: React.ReactNode }): React.ReactElement {
  return <Text style={styles.section}>{children}</Text>;
}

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
  header: { paddingHorizontal: 16, paddingTop: 20, paddingBottom: 12 },
  step: { color: palette.accent, fontSize: 12, fontWeight: '700', letterSpacing: 0.8 },
  title: { color: palette.text, fontSize: 24, fontWeight: '700', marginTop: 2 },
  scroll: { padding: 12, paddingBottom: 56 },
  notice: {
    backgroundColor: palette.surface,
    borderLeftWidth: 4,
    marginHorizontal: 12,
    marginBottom: 10,
    borderRadius: 6,
    padding: 12,
  },
  noticeTitle: { fontSize: 14, fontWeight: '700' },
  noticeDetail: { color: palette.textDim, fontSize: 13, marginTop: 4, lineHeight: 19 },
  card: {
    backgroundColor: palette.surface,
    borderRadius: 8,
    borderWidth: 1,
    borderColor: palette.line,
    padding: 14,
    marginBottom: 10,
  },
  big: { borderRadius: 8, paddingVertical: 16, paddingHorizontal: 18, marginTop: 12 },
  bigText: { color: '#ffffff', fontSize: 17, fontWeight: '700', textAlign: 'center' },
  bigDetail: {
    color: '#eef2f8',
    fontSize: 12,
    textAlign: 'center',
    marginTop: 4,
    lineHeight: 17,
  },
  field: { marginBottom: 14 },
  fieldLabel: { color: palette.text, fontSize: 14, fontWeight: '600', marginBottom: 6 },
  input: {
    backgroundColor: palette.surface,
    borderWidth: 1,
    borderColor: palette.line,
    borderRadius: 6,
    color: palette.text,
    fontSize: 16,
    paddingHorizontal: 12,
    paddingVertical: 12,
  },
  hint: { color: palette.textDim, fontSize: 12, marginTop: 5, lineHeight: 17 },
  choiceRow: { flexDirection: 'row', flexWrap: 'wrap' },
  choice: {
    borderWidth: 1,
    borderColor: palette.line,
    backgroundColor: palette.surface,
    borderRadius: 6,
    paddingHorizontal: 14,
    paddingVertical: 11,
    marginRight: 8,
    marginBottom: 8,
  },
  choiceActive: { borderColor: palette.accent, backgroundColor: '#e6efff' },
  choiceText: { color: palette.textDim, fontSize: 14 },
  choiceTextActive: { color: palette.accent, fontWeight: '700' },
  checkRow: {
    flexDirection: 'row',
    backgroundColor: palette.surface,
    borderWidth: 1,
    borderColor: palette.line,
    borderRadius: 8,
    padding: 12,
    marginBottom: 8,
  },
  box: {
    width: 26,
    height: 26,
    borderRadius: 5,
    borderWidth: 2,
    borderColor: palette.line,
    alignItems: 'center',
    justifyContent: 'center',
    marginRight: 12,
  },
  boxMark: { color: '#ffffff', fontSize: 15, fontWeight: '700' },
  checkBody: { flex: 1 },
  checkLabel: { color: palette.text, fontSize: 15, fontWeight: '600', lineHeight: 20 },
  checkDetail: { color: palette.textDim, fontSize: 12, marginTop: 4, lineHeight: 17 },
  section: {
    color: palette.textDim,
    fontSize: 12,
    fontWeight: '700',
    letterSpacing: 0.7,
    marginTop: 16,
    marginBottom: 8,
    textTransform: 'uppercase',
  },
  fact: { flexDirection: 'row', paddingVertical: 5 },
  factLabel: { color: palette.textDim, fontSize: 13, width: 140 },
  factValue: { color: palette.text, fontSize: 13, flex: 1, lineHeight: 18 },
});
