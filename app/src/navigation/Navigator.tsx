/**
 * The shell: a header, one of five screens, and a tab bar.
 *
 * There is no navigation library. Five tabs with no stack, no deep links and no
 * modal routes is a `useState` and a switch; a dependency that brings a native
 * module, a linking config and a version matrix to do that is a dependency that
 * will one day break an app release for a house that needed a leak alert.
 *
 * The language switch is in the header rather than buried in settings. The
 * person who most needs Malayalam is frequently not the person who set the
 * phone up, and asking them to find a settings page in English to get out of
 * English is the joke that writes itself.
 */

import React, { useCallback, useState } from 'react';
import { Pressable, SafeAreaView, StyleSheet, Text, View } from 'react-native';
import { HomeScreen } from '../screens/home/HomeScreen';
import { EnergyScreen } from '../screens/energy/EnergyScreen';
import { RoomsScreen } from '../screens/rooms/RoomsScreen';
import { HealthScreen } from '../screens/health/HealthScreen';
import { GuardianScreen } from '../screens/guardian/GuardianScreen';
import { st } from '../components/i18n';
import { colour, radius, space, TOUCH_TARGET, type } from '../components/theme';
import { getLocale, setLocale, type Locale } from '../i18n';
import type { VeyvizClient } from '../api/client';
import type { ShellDataSource } from '../screens/shell/source';
import type { ScreenProps } from '../screens/shell/props';
import { badgeCount, DEFAULT_TAB, TABS, tabLabel, type TabId } from './tabs';
import { useConnectionStatus, useShellData } from './useShellData';

export interface NavigatorProps {
  readonly client: VeyvizClient | null;
  readonly source: ShellDataSource;
  readonly initialTab?: TabId;
}

const SCREENS: Readonly<Record<TabId, (props: ScreenProps) => React.ReactElement>> = {
  home: HomeScreen,
  energy: EnergyScreen,
  rooms: RoomsScreen,
  health: HealthScreen,
  guardian: GuardianScreen,
};

export function Navigator(props: NavigatorProps): React.ReactElement {
  const [tab, setTab] = useState<TabId>(props.initialTab ?? DEFAULT_TAB);
  const [locale, setActiveLocale] = useState<Locale>(getLocale());
  const status = useConnectionStatus(props.client);
  const { data, loading, reload } = useShellData(props.source, props.client, status);

  const switchLanguage = useCallback(() => {
    const next: Locale = locale === 'en' ? 'ml' : 'en';
    // The module-level locale is what `st()` reads; the state exists so React
    // re-renders the tree that has already been translated once.
    setLocale(next);
    setActiveLocale(next);
  }, [locale]);

  const ActiveScreen = SCREENS[tab];
  const screenProps: ScreenProps = {
    data,
    status,
    locale,
    client: props.client,
    onRefresh: reload,
    refreshing: loading,
  };

  return (
    <SafeAreaView style={styles.root}>
      <View style={styles.header}>
        <Text style={styles.brand}>{st('app.name', undefined, { locale })}</Text>
        <View style={styles.grow} />
        <View style={[styles.statusPill, statusStyle(status.state)]}>
          <Text style={styles.statusText}>
            {st(`connection.${status.state}`, undefined, { locale })}
          </Text>
        </View>
        <Pressable
          accessibilityRole="button"
          accessibilityLabel={st(locale === 'en' ? 'language.ml' : 'language.en', undefined, { locale })}
          onPress={switchLanguage}
          style={styles.language}
        >
          <Text style={styles.languageText}>
            {st(locale === 'en' ? 'language.ml' : 'language.en', undefined, { locale })}
          </Text>
        </Pressable>
      </View>

      <View style={styles.body}>
        <ActiveScreen {...screenProps} />
      </View>

      <View style={styles.tabBar}>
        {TABS.map((descriptor) => {
          const active = descriptor.id === tab;
          const badge = badgeCount(descriptor.id, data);
          const label = tabLabel(descriptor, locale);
          return (
            <Pressable
              key={descriptor.id}
              accessibilityRole="tab"
              accessibilityState={{ selected: active }}
              accessibilityLabel={label}
              onPress={() => setTab(descriptor.id)}
              style={styles.tab}
            >
              <View>
                <Text style={[styles.glyph, active ? styles.glyphActive : null]}>
                  {descriptor.glyph}
                </Text>
                {badge > 0 ? (
                  <View style={styles.badge}>
                    <Text style={styles.badgeText}>{String(badge)}</Text>
                  </View>
                ) : null}
              </View>
              <Text style={[styles.tabLabel, active ? styles.tabLabelActive : null]}>{label}</Text>
            </Pressable>
          );
        })}
      </View>
    </SafeAreaView>
  );
}

function statusStyle(state: 'local' | 'remote' | 'offline'): { backgroundColor: string } {
  if (state === 'local') return { backgroundColor: colour.onWash };
  if (state === 'remote') return { backgroundColor: colour.infoWash };
  return { backgroundColor: colour.offlineWash };
}

const styles = StyleSheet.create({
  root: { flex: 1, backgroundColor: colour.background },
  grow: { flex: 1 },
  header: {
    flexDirection: 'row',
    alignItems: 'center',
    paddingHorizontal: space.large,
    paddingVertical: space.small,
  },
  brand: { fontSize: type.heading, fontWeight: '700', color: colour.text },
  statusPill: {
    borderRadius: radius.pill,
    paddingHorizontal: space.medium,
    paddingVertical: space.tight,
    marginRight: space.small,
  },
  statusText: { fontSize: type.caption, color: colour.text, fontWeight: '600' },
  language: {
    minHeight: TOUCH_TARGET,
    justifyContent: 'center',
    paddingHorizontal: space.small,
  },
  languageText: { fontSize: type.caption, color: colour.info, fontWeight: '700' },
  body: { flex: 1 },
  tabBar: {
    flexDirection: 'row',
    borderTopWidth: StyleSheet.hairlineWidth,
    borderTopColor: colour.border,
    backgroundColor: colour.surface,
  },
  tab: {
    flex: 1,
    minHeight: TOUCH_TARGET + space.medium,
    alignItems: 'center',
    justifyContent: 'center',
    paddingVertical: space.small,
  },
  glyph: { fontSize: 20, color: colour.textMuted, textAlign: 'center' },
  glyphActive: { color: colour.on },
  tabLabel: { fontSize: type.caption, color: colour.textMuted },
  tabLabelActive: { color: colour.text, fontWeight: '700' },
  badge: {
    position: 'absolute',
    top: -4,
    right: -10,
    minWidth: 16,
    height: 16,
    borderRadius: radius.pill,
    backgroundColor: colour.safety,
    alignItems: 'center',
    justifyContent: 'center',
    paddingHorizontal: 4,
  },
  badgeText: { fontSize: 10, color: colour.surface, fontWeight: '700' },
});
