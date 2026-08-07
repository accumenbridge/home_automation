/**
 * The slab gauge.
 *
 * Three things on one axis of units, and the whole screen exists so that a
 * household can see them together:
 *
 * * where the meter is **now** -- solid, because it is measured;
 * * where the cycle is **heading** -- a band, not a point, because it is an
 *   extrapolation with an interval around it, and drawing it as a needle would
 *   claim a precision the arithmetic does not have;
 * * every **boundary** the bill steps at, from the hub's own table. Not one
 *   boundary at 250: a bi-monthly household's first cliff is 500, and 500 is
 *   the steepest single unit in the domestic tariff.
 *
 * Plain `View`s, no SVG and no chart library. A gauge is two rectangles and a
 * row of ticks, and a megabyte of charting to draw it is a megabyte on a phone
 * that has to open in under a second on a rural connection.
 */

import React from 'react';
import { StyleSheet, Text, View, type LayoutChangeEvent } from 'react-native';
import { colour, radius, space, type } from './theme';
import type { GaugeView } from '../screens/energy/model';

const TRACK_HEIGHT = 26;

export function SlabGauge(props: {
  gauge: GaugeView;
  /** Rendered under the track. Already translated by the screen's model. */
  caption?: string | null;
}): React.ReactElement {
  const [width, setWidth] = React.useState(0);
  const { gauge } = props;
  const projection = gauge.projection;
  const nextTick = gauge.ticks.find((tick) => tick.isNext);
  const crossedNext = nextTick !== undefined && gauge.nowUnits > nextTick.units;
  const closing =
    nextTick !== undefined && !crossedNext && projection !== null && projection.units > nextTick.units;

  const fillColour = crossedNext ? colour.gaugeOver : closing ? colour.gaugeNear : colour.gaugeFill;

  return (
    <View onLayout={(event: LayoutChangeEvent) => setWidth(event.nativeEvent.layout.width)}>
      <View style={styles.track}>
        {projection !== null ? (
          <View
            style={[
              styles.projection,
              {
                left: `${projection.lowPosition * 100}%`,
                width: `${Math.max(0.5, (projection.highPosition - projection.lowPosition) * 100)}%`,
              },
            ]}
          />
        ) : null}
        <View style={[styles.fill, { width: `${gauge.nowPosition * 100}%`, backgroundColor: fillColour }]} />
        {gauge.ticks.map((tick) => (
          <View
            key={tick.units}
            style={[
              styles.tick,
              { left: `${tick.position * 100}%` },
              tick.isNext ? styles.tickNext : null,
              tick.crossed ? styles.tickCrossed : null,
            ]}
          />
        ))}
        {projection !== null ? (
          <View style={[styles.projectionMark, { left: `${projection.position * 100}%` }]} />
        ) : null}
      </View>

      {/* Tick labels, laid out against the measured width so the first and the
          last do not fall off the ends of the card. */}
      <View style={styles.tickLabels}>
        {gauge.ticks.map((tick) => (
          <Text
            key={tick.units}
            style={[
              styles.tickLabel,
              {
                left: Math.max(0, Math.min(width - 34, tick.position * width - 17)),
              },
              tick.isNext ? styles.tickLabelNext : null,
            ]}
          >
            {tick.label}
          </Text>
        ))}
      </View>

      {props.caption !== null && props.caption !== undefined ? (
        <Text style={styles.caption}>{props.caption}</Text>
      ) : null}
    </View>
  );
}

const styles = StyleSheet.create({
  track: {
    height: TRACK_HEIGHT,
    borderRadius: radius.small,
    backgroundColor: colour.gaugeTrack,
    overflow: 'hidden',
    marginTop: space.small,
  },
  fill: { position: 'absolute', top: 0, bottom: 0, left: 0 },
  projection: {
    position: 'absolute',
    top: 0,
    bottom: 0,
    backgroundColor: colour.estimateWash,
    borderColor: colour.gaugeProjection,
    borderWidth: 1,
    borderStyle: 'dashed',
  },
  projectionMark: {
    position: 'absolute',
    top: 0,
    bottom: 0,
    width: 2,
    marginLeft: -1,
    backgroundColor: colour.gaugeProjection,
  },
  tick: { position: 'absolute', top: 0, bottom: 0, width: 2, marginLeft: -1, backgroundColor: colour.textMuted },
  tickNext: { backgroundColor: colour.safety, width: 3 },
  tickCrossed: { backgroundColor: colour.border },
  tickLabels: { height: type.caption + space.small, marginTop: space.tight },
  tickLabel: { position: 'absolute', width: 34, textAlign: 'center', fontSize: type.caption, color: colour.textMuted },
  tickLabelNext: { color: colour.safety, fontWeight: '700' },
  caption: { fontSize: type.caption, color: colour.textMuted, marginTop: space.small },
});
