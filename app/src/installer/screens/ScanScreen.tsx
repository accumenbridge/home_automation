/**
 * Step 1 — scan the sticker.
 *
 * The camera is injected: `onScanRequest` opens whatever barcode scanner the
 * app is built with and calls back with a string. This screen owns the *parse*,
 * the rejection wording, and the manual-entry fallback for a sticker that has
 * been painted over — which happens more often than anyone plans for.
 *
 * It works with no network of any kind, and says so, because an installer whose
 * first screen shows a spinner will assume the app needs the internet and stop.
 */

import React, { useState } from 'react';
import { StyleSheet, Text, View } from 'react-native';

import { QrRejected, adviceFor, parseDeviceQr } from '../qr';
import { connectivityLine, palette } from '../ui';
import type { ProvisionedNode } from '../session';
import { BigButton, Card, Fact, Field, Notice, Screen, SectionTitle } from './components';

export interface ScanScreenProps {
  readonly nodes: readonly ProvisionedNode[];
  readonly reachability: { hub: boolean; cloud: boolean };
  /** Open the camera. Resolves with the decoded payload, or null if cancelled. */
  readonly onScanRequest: () => Promise<string | null>;
  readonly onScanned: (payload: string) => Promise<void>;
  readonly onContinue: (node: ProvisionedNode) => void;
}

export function ScanScreen(props: ScanScreenProps): React.ReactElement {
  const [error, setError] = useState<{ message: string; advice: string } | null>(null);
  const [manual, setManual] = useState('');
  const [busy, setBusy] = useState(false);
  const connectivity = connectivityLine(props.reachability);

  const accept = async (payload: string): Promise<void> => {
    setBusy(true);
    try {
      // Parse here as well as in the session so the rejection can be shown with
      // its advice; the session parses again because it must never trust a
      // caller to have done it.
      parseDeviceQr(payload);
      await props.onScanned(payload);
      setError(null);
      setManual('');
    } catch (caught) {
      if (caught instanceof QrRejected) {
        setError({ message: caught.message, advice: adviceFor(caught.reason) });
      } else {
        setError({
          message: caught instanceof Error ? caught.message : String(caught),
          advice: 'Check the module against the ones already scanned below.',
        });
      }
    } finally {
      setBusy(false);
    }
  };

  return (
    <Screen
      step="STEP 1 OF 4"
      title="Scan the module"
      banner={
        <Notice
          tone={connectivity.tone}
          title={props.reachability.hub ? 'Hub reachable' : 'Working offline'}
          detail={connectivity.text}
        />
      }
    >
      {error !== null ? (
        <Notice tone="error" title={error.message} detail={error.advice} />
      ) : null}

      <BigButton
        label="Open the scanner"
        disabled={busy}
        detail="The sticker is on the side of the module, next to the terminal numbers."
        onPress={() => {
          void (async () => {
            const payload = await props.onScanRequest();
            if (payload !== null) {
              await accept(payload);
            }
          })();
        }}
      />

      <SectionTitle>If the sticker will not scan</SectionTitle>
      <Card>
        <Field
          label="Type the code from the sticker"
          value={manual}
          onChange={setManual}
          placeholder="VEYVIZ:1|N=…"
          hint="Only if the sticker is damaged. A typed key that is one character out produces a node the hub cannot decrypt, and you will find out after the plate is back on."
        />
        <BigButton
          label="Use this code"
          disabled={manual.trim().length === 0 || busy}
          onPress={() => void accept(manual)}
        />
      </Card>

      <SectionTitle>Scanned on this job ({props.nodes.length})</SectionTitle>
      {props.nodes.length === 0 ? (
        <Card>
          <Text style={styles.empty}>
            Nothing scanned yet. Everything you scan is saved on this phone straight away —
            there is no need for the hub or the internet to be up first.
          </Text>
        </Card>
      ) : null}
      {props.nodes.map((node) => (
        <Card key={node.name} onPress={() => props.onContinue(node)} accessibilityLabel={node.name}>
          <View style={styles.top}>
            <Text style={styles.name}>{node.name}</Text>
            <Text style={[styles.state, node.room === null ? styles.todo : styles.done]}>
              {node.room === null ? 'Needs a room' : node.room}
            </Text>
          </View>
          <Fact label="Type" value={node.deviceType} />
          <Fact label="MAC" value={node.mac} />
          <Fact
            label="Key"
            value={
              node.encryptionKey.length > 0
                ? 'on the sticker, held on this phone only'
                : 'none on the sticker — this node is unencrypted'
            }
          />
          <Fact
            label="Hub"
            value={node.acceptedByHub ? 'accepted' : 'not sent yet — waiting for the hub'}
          />
        </Card>
      ))}
    </Screen>
  );
}

const styles = StyleSheet.create({
  top: { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center', marginBottom: 6 },
  name: { color: palette.text, fontSize: 17, fontWeight: '700' },
  state: { fontSize: 13, fontWeight: '600' },
  todo: { color: palette.warn },
  done: { color: palette.ok },
  empty: { color: palette.textDim, fontSize: 13, lineHeight: 19 },
});
