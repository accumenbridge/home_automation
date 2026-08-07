/**
 * Step 2 — say which room this module is going in.
 *
 * Asked while the installer is holding the module and standing in the room,
 * because the alternative is doing it later from a list of MAC addresses in a
 * van, and that is how a customer ends up with a light called `sw_bed1` in
 * their kitchen.
 *
 * Entirely local. Nothing here needs the hub; the assignment is queued.
 */

import React, { useState } from 'react';
import { StyleSheet, Text, View } from 'react-native';

import { palette } from '../ui';
import type { ProvisionedNode } from '../session';
import { BigButton, Card, Choice, Field, Notice, Screen, SectionTitle } from './components';

export interface RoomAssignScreenProps {
  readonly node: ProvisionedNode;
  /** Rooms already used on this job, offered as one tap each. */
  readonly knownRooms: readonly string[];
  readonly onAssign: (room: string) => Promise<void>;
  readonly onBack: () => void;
}

/** The rooms a Kerala house survey usually names, offered before typing. */
export const COMMON_ROOMS: readonly string[] = [
  'Living',
  'Kitchen',
  'Bed 1',
  'Bed 2',
  'Bed 3',
  'Bath 1',
  'Bath 2',
  'Dining',
  'Pooja',
  'Utility',
  'Terrace',
  'Portico',
  'Gate',
  'Distribution board',
];

export function RoomAssignScreen(props: RoomAssignScreenProps): React.ReactElement {
  const [room, setRoom] = useState(props.node.room ?? '');
  const [error, setError] = useState<string | null>(null);
  const choices = [...new Set([...props.knownRooms, ...COMMON_ROOMS])];

  return (
    <Screen step="STEP 2 OF 4" title={`Where is ${props.node.name} going?`}>
      {error !== null ? <Notice tone="error" title={error} /> : null}

      <Notice
        tone="ok"
        title="This is what the customer will see it called"
        detail="Every screen in their app names this node by its room, forever. Get it right while you are standing in the room."
      />

      <Choice
        label="Room"
        options={choices.map((name) => ({ key: name, label: name }))}
        value={choices.includes(room) ? room : null}
        onChange={setRoom}
      />

      <Field
        label="Or type it"
        value={room}
        onChange={setRoom}
        placeholder="e.g. Bed 2"
        hint="Use the customer's word for the room, not the plan's."
      />

      <Card>
        <View style={styles.row}>
          <Text style={styles.label}>Module</Text>
          <Text style={styles.value}>
            {props.node.name} · {props.node.deviceType}
          </Text>
        </View>
        <View style={styles.row}>
          <Text style={styles.label}>Reaches the hub as</Text>
          <Text style={styles.value}>{props.node.host}</Text>
        </View>
      </Card>

      <SectionTitle>Next</SectionTitle>
      <BigButton
        label="Save and measure the signal"
        disabled={room.trim().length === 0}
        detail="Nothing is sent anywhere yet. It is saved on this phone."
        onPress={() => {
          void (async () => {
            try {
              await props.onAssign(room.trim());
              setError(null);
            } catch (caught) {
              setError(caught instanceof Error ? caught.message : String(caught));
            }
          })();
        }}
      />
      <BigButton label="Back" tone={palette.quiet} onPress={props.onBack} />
    </Screen>
  );
}

const styles = StyleSheet.create({
  row: { flexDirection: 'row', paddingVertical: 5 },
  label: { color: palette.textDim, fontSize: 13, width: 150 },
  value: { color: palette.text, fontSize: 13, flex: 1 },
});
