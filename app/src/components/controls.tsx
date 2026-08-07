/**
 * Everything a customer can press.
 *
 * ONE RULE, AND IT IS THE POINT OF THIS FILE
 * ------------------------------------------
 * Every component here takes a {@link ControlView} and passes
 * `disabled={!control.enabled}` to the underlying `Pressable` or `Switch`. Not
 * a grey tint, not an `onPress` that returns early -- the platform's own
 * disabled flag, so the widget does not take the touch, does not animate, and
 * is announced as disabled by TalkBack. A greyed control that still fires is a
 * control that sends a command into a dead link, and the customer learns that
 * pressing things does nothing rather than that the house is unreachable.
 *
 * The reason sits under it in words, because a disabled button with no
 * explanation is indistinguishable from a broken app.
 */

import React, { useState } from 'react';
import {
  Modal,
  PanResponder,
  Pressable,
  StyleSheet,
  Switch,
  Text,
  View,
  type LayoutChangeEvent,
} from 'react-native';
import { colour, radius, space, TOUCH_TARGET, type } from './theme';
import type { ConfirmView, ControlView } from '../screens/shell/types';

export function ActionButton(props: {
  control: ControlView;
  onPress: (control: ControlView) => void;
  emphasis?: 'primary' | 'secondary' | 'danger';
  busy?: boolean;
}): React.ReactElement {
  const emphasis = props.emphasis ?? 'secondary';
  const [confirming, setConfirming] = useState(false);
  const enabled = props.control.enabled && !props.busy;
  return (
    <View>
      <Pressable
        accessibilityRole="button"
        accessibilityState={{ disabled: !enabled, busy: props.busy === true }}
        accessibilityLabel={props.control.label}
        disabled={!enabled}
        onPress={() => {
          if (props.control.confirm !== null) {
            setConfirming(true);
            return;
          }
          props.onPress(props.control);
        }}
        style={({ pressed }) => [
          styles.button,
          emphasis === 'primary' ? styles.buttonPrimary : null,
          emphasis === 'danger' ? styles.buttonDanger : null,
          !enabled ? styles.buttonDisabled : null,
          pressed && enabled ? styles.buttonPressed : null,
        ]}
      >
        <Text
          style={[
            styles.buttonText,
            emphasis === 'primary' || emphasis === 'danger' ? styles.buttonTextInverse : null,
            !enabled ? styles.buttonTextDisabled : null,
          ]}
        >
          {props.control.label}
        </Text>
      </Pressable>
      {props.control.disabledReason !== null ? (
        <Text style={styles.reason}>{props.control.disabledReason}</Text>
      ) : null}
      {props.control.confirm !== null ? (
        <ConfirmDialog
          visible={confirming}
          confirm={props.control.confirm}
          onCancel={() => setConfirming(false)}
          onConfirm={() => {
            setConfirming(false);
            props.onPress(props.control);
          }}
        />
      ) : null}
    </View>
  );
}

/**
 * A room's switch: a name, its state in words, and a toggle.
 *
 * The state is in words as well as in the toggle's position because "on" and
 * "unknown" look the same on a switch, and they are not the same at all -- the
 * hub could not read it, which is rule 3 of the architecture arriving on a
 * screen.
 */
export function ToggleTile(props: {
  label: string;
  stateLabel: string;
  on: boolean | null;
  control: ControlView;
  onPress: (control: ControlView) => void;
  detail?: string | null;
}): React.ReactElement {
  return (
    <View style={styles.tile}>
      <View style={styles.tileText}>
        <Text style={styles.tileLabel}>{props.label}</Text>
        <Text style={[styles.tileState, props.on === null ? styles.tileStateUnknown : null]}>
          {props.stateLabel}
        </Text>
        {props.detail !== null && props.detail !== undefined ? (
          <Text style={styles.reason}>{props.detail}</Text>
        ) : null}
        {props.control.disabledReason !== null ? (
          <Text style={styles.reason}>{props.control.disabledReason}</Text>
        ) : null}
      </View>
      <Switch
        accessibilityLabel={props.label}
        accessibilityState={{ disabled: !props.control.enabled, checked: props.on === true }}
        disabled={!props.control.enabled}
        value={props.on === true}
        onValueChange={() => props.onPress(props.control)}
        trackColor={{ true: colour.on, false: colour.gaugeTrack }}
      />
    </View>
  );
}

/**
 * The dialogue in front of anything with a consequence.
 *
 * The body says what will physically happen, not "are you sure": a customer who
 * is about to stop every tap in their house is entitled to be told that is what
 * the button does.
 */
export function ConfirmDialog(props: {
  visible: boolean;
  confirm: ConfirmView;
  onConfirm: () => void;
  onCancel: () => void;
}): React.ReactElement {
  return (
    <Modal
      visible={props.visible}
      transparent
      animationType="fade"
      onRequestClose={props.onCancel}
    >
      <View style={styles.modalBackdrop}>
        <View style={styles.modalCard}>
          <Text style={styles.modalTitle}>{props.confirm.title}</Text>
          <Text style={styles.modalBody}>{props.confirm.body}</Text>
          <View style={styles.modalButtons}>
            <Pressable
              accessibilityRole="button"
              onPress={props.onCancel}
              style={[styles.button, styles.modalButton]}
            >
              <Text style={styles.buttonText}>{props.confirm.cancelLabel}</Text>
            </Pressable>
            <Pressable
              accessibilityRole="button"
              onPress={props.onConfirm}
              style={[styles.button, styles.buttonDanger, styles.modalButton]}
            >
              <Text style={[styles.buttonText, styles.buttonTextInverse]}>
                {props.confirm.confirmLabel}
              </Text>
            </Pressable>
          </View>
        </View>
      </View>
    </Modal>
  );
}

/**
 * A discrete slider.
 *
 * Drag or tap; the value snaps to the step, and nothing is sent until the
 * finger lifts -- a slider that fired on every pixel would put forty writes
 * through the hub for one adjustment. Disabled means it does not respond to the
 * gesture at all.
 */
export function StepSlider(props: {
  value: number;
  min: number;
  max: number;
  step: number;
  enabled: boolean;
  label: string;
  onCommit: (value: number) => void;
}): React.ReactElement {
  const [width, setWidth] = useState(0);
  const [dragging, setDragging] = useState<number | null>(null);
  const shown = dragging ?? props.value;
  const span = Math.max(1, props.max - props.min);
  const fraction = Math.min(1, Math.max(0, (shown - props.min) / span));

  const valueAt = (x: number): number => {
    if (width <= 0) {
      return props.value;
    }
    const raw = props.min + (Math.min(width, Math.max(0, x)) / width) * span;
    const snapped = Math.round(raw / props.step) * props.step;
    return Math.min(props.max, Math.max(props.min, snapped));
  };

  const responder = React.useMemo(
    () =>
      PanResponder.create({
        onStartShouldSetPanResponder: () => props.enabled,
        onMoveShouldSetPanResponder: () => props.enabled,
        onPanResponderGrant: (event) => setDragging(valueAt(event.nativeEvent.locationX)),
        onPanResponderMove: (event, gesture) => {
          const start = event.nativeEvent.locationX;
          setDragging(valueAt(start + gesture.dx));
        },
        onPanResponderRelease: (event, gesture) => {
          const settled = valueAt(event.nativeEvent.locationX + gesture.dx);
          setDragging(null);
          if (settled !== props.value) {
            props.onCommit(settled);
          }
        },
        onPanResponderTerminate: () => setDragging(null),
      }),
    // Rebuilt when the geometry or the enablement changes, so a slider that
    // becomes disabled mid-drag stops responding rather than finishing.
    [width, props.enabled, props.value, props.min, props.max, props.step],
  );

  return (
    <View
      accessibilityRole="adjustable"
      accessibilityLabel={props.label}
      accessibilityState={{ disabled: !props.enabled }}
      accessibilityValue={{ min: props.min, max: props.max, now: shown }}
      style={styles.sliderArea}
      onLayout={(event: LayoutChangeEvent) => setWidth(event.nativeEvent.layout.width)}
      {...responder.panHandlers}
    >
      <View style={[styles.sliderTrack, !props.enabled ? styles.sliderDisabled : null]}>
        <View style={[styles.sliderFill, { width: `${fraction * 100}%` }]} />
      </View>
      <View style={[styles.sliderThumb, { left: `${fraction * 100}%` }]} />
    </View>
  );
}

/** Two buttons and a value between them. For a setpoint, where a slider lies. */
export function Stepper(props: {
  value: string;
  down: ControlView;
  up: ControlView;
  onPress: (control: ControlView) => void;
}): React.ReactElement {
  return (
    <View style={styles.stepper}>
      <ActionButton control={props.down} onPress={props.onPress} />
      <Text style={styles.stepperValue}>{props.value}</Text>
      <ActionButton control={props.up} onPress={props.onPress} />
    </View>
  );
}

const styles = StyleSheet.create({
  button: {
    minHeight: TOUCH_TARGET,
    minWidth: TOUCH_TARGET,
    justifyContent: 'center',
    alignItems: 'center',
    paddingHorizontal: space.large,
    borderRadius: radius.medium,
    backgroundColor: colour.surfaceSunken,
    borderWidth: StyleSheet.hairlineWidth,
    borderColor: colour.border,
  },
  buttonPrimary: { backgroundColor: colour.on, borderColor: colour.on },
  buttonDanger: { backgroundColor: colour.safety, borderColor: colour.safety },
  buttonDisabled: { backgroundColor: colour.offlineWash, borderColor: colour.border },
  buttonPressed: { opacity: 0.7 },
  buttonText: { fontSize: type.body, fontWeight: '600', color: colour.text },
  buttonTextInverse: { color: colour.surface },
  buttonTextDisabled: { color: colour.textMuted },
  reason: { fontSize: type.caption, color: colour.textMuted, marginTop: space.tight },
  tile: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    paddingVertical: space.small,
  },
  tileText: { flex: 1, paddingRight: space.medium },
  tileLabel: { fontSize: type.body, color: colour.text, fontWeight: '600' },
  tileState: { fontSize: type.caption, color: colour.textMuted },
  tileStateUnknown: { fontStyle: 'italic' },
  modalBackdrop: {
    flex: 1,
    backgroundColor: 'rgba(23, 21, 18, 0.45)',
    justifyContent: 'center',
    padding: space.large,
  },
  modalCard: {
    backgroundColor: colour.surface,
    borderRadius: radius.large,
    padding: space.large,
  },
  modalTitle: { fontSize: type.heading, fontWeight: '700', color: colour.text },
  modalBody: {
    fontSize: type.body,
    color: colour.text,
    marginTop: space.small,
    lineHeight: type.body * 1.4,
  },
  modalButtons: {
    flexDirection: 'row',
    justifyContent: 'flex-end',
    marginTop: space.large,
  },
  modalButton: { marginLeft: space.small },
  sliderArea: { height: TOUCH_TARGET, justifyContent: 'center' },
  sliderTrack: {
    height: 6,
    borderRadius: radius.pill,
    backgroundColor: colour.gaugeTrack,
    overflow: 'hidden',
  },
  sliderDisabled: { opacity: 0.5 },
  sliderFill: { height: 6, backgroundColor: colour.info },
  sliderThumb: {
    position: 'absolute',
    width: 22,
    height: 22,
    marginLeft: -11,
    borderRadius: radius.pill,
    backgroundColor: colour.surface,
    borderWidth: 2,
    borderColor: colour.info,
  },
  stepper: { flexDirection: 'row', alignItems: 'center' },
  stepperValue: {
    fontSize: type.title,
    fontWeight: '600',
    color: colour.text,
    marginHorizontal: space.large,
  },
});
