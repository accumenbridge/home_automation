/**
 * The outbox — everything this phone still owes a server.
 *
 * This screen exists so that an installer can answer, out loud, to a customer
 * standing next to them: "is it all saved?" The answer is always yes, and this
 * is where they show it. The wording therefore avoids "pending writes" and
 * "queue depth" and says what each item is in the words a person would use.
 *
 * Nothing here retries automatically on a tap-by-tap basis; `session.sync()` is
 * called on foreground and on network change, and this screen just triggers it
 * and shows what happened.
 */

import React, { useState } from 'react';
import { StyleSheet, Text, View } from 'react-native';

import { describeOp, type OutboxSnapshot } from '../outbox';
import { palette } from '../ui';
import type { Reachability } from '../checklist';
import { BigButton, Card, Notice, Screen, SectionTitle } from './components';

export interface OutboxScreenProps {
  readonly snapshot: OutboxSnapshot;
  readonly reachability: Reachability;
  readonly lastSyncAt: number | null;
  readonly lastSyncError: string | null;
  readonly now: number;
  readonly onSync: () => Promise<void>;
  readonly onDiscard: (id: string) => Promise<void>;
}

export function OutboxScreen(props: OutboxScreenProps): React.ReactElement {
  const [busy, setBusy] = useState(false);
  const { snapshot } = props;
  const empty = snapshot.ops.length === 0;

  return (
    <Screen
      title="Waiting to send"
      step={empty ? 'NOTHING WAITING' : `${snapshot.ops.length} ITEM(S)`}
      banner={
        empty ? (
          <Notice
            tone="ok"
            title="Everything has been sent"
            detail="Nothing is being held on this phone."
          />
        ) : (
          <Notice
            tone="warn"
            title="Everything below is saved on this phone"
            detail="None of it is lost, and none of it needs you to stay here. It goes out the moment there is a link."
          />
        )
      }
    >
      {props.lastSyncError !== null ? (
        <Notice tone="error" title="The last attempt to send failed" detail={props.lastSyncError} />
      ) : null}

      <Card>
        <View style={styles.row}>
          <Text style={styles.label}>Hub</Text>
          <Text style={[styles.value, props.reachability.hub ? styles.ok : styles.warn]}>
            {props.reachability.hub ? 'reachable' : 'not on the network yet'}
          </Text>
        </View>
        <View style={styles.row}>
          <Text style={styles.label}>Internet</Text>
          <Text style={[styles.value, props.reachability.cloud ? styles.ok : styles.warn]}>
            {props.reachability.cloud ? 'reachable' : 'none here'}
          </Text>
        </View>
        <View style={styles.row}>
          <Text style={styles.label}>Waiting for the hub</Text>
          <Text style={styles.value}>{snapshot.waitingOnHub}</Text>
        </View>
        <View style={styles.row}>
          <Text style={styles.label}>Waiting for the internet</Text>
          <Text style={styles.value}>{snapshot.waitingOnCloud}</Text>
        </View>
      </Card>

      <BigButton
        label="Try sending now"
        disabled={busy || empty}
        onPress={() => {
          void (async () => {
            setBusy(true);
            try {
              await props.onSync();
            } finally {
              setBusy(false);
            }
          })();
        }}
      />

      {snapshot.failing.length > 0 ? (
        <Notice
          tone="error"
          title={`${snapshot.failing.length} item(s) have failed three or more times`}
          detail="Something is refusing them rather than being unreachable. Call the office before discarding anything."
        />
      ) : null}

      <SectionTitle>Items</SectionTitle>
      {snapshot.ops.map((op) => (
        <Card key={op.id}>
          <Text style={styles.what}>{describeOp(op)}</Text>
          <Text style={styles.meta}>
            {op.target === 'hub' ? 'Goes to the hub' : 'Goes to the cloud'}
            {op.attempts > 0 ? ` · tried ${op.attempts} time(s)` : ''}
          </Text>
          {op.lastError !== null ? <Text style={styles.error}>{op.lastError}</Text> : null}
          {op.attempts >= 3 ? (
            <Text
              accessibilityRole="button"
              style={styles.discard}
              onPress={() => void props.onDiscard(op.id)}
            >
              Discard this item
            </Text>
          ) : null}
        </Card>
      ))}
    </Screen>
  );
}

const styles = StyleSheet.create({
  row: { flexDirection: 'row', paddingVertical: 5 },
  label: { color: palette.textDim, fontSize: 13, flex: 1 },
  value: { color: palette.text, fontSize: 13, fontWeight: '600' },
  ok: { color: palette.ok },
  warn: { color: palette.warn },
  what: { color: palette.text, fontSize: 15, fontWeight: '600', lineHeight: 20 },
  meta: { color: palette.textDim, fontSize: 12, marginTop: 5 },
  error: { color: palette.danger, fontSize: 12, marginTop: 5, lineHeight: 17 },
  discard: { color: palette.danger, fontSize: 13, marginTop: 10, fontWeight: '600' },
});
