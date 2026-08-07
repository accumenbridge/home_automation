/**
 * Camera health, judged rather than displayed.
 *
 * A camera page that lists "Camera 3 — 11 fps" makes the shop owner do the
 * work. This module does it: each stream gets a verdict, and each verdict comes
 * with a sentence they can forward to whoever installed the CCTV.
 *
 * THE VERDICT THAT MATTERS IS `blind`
 * -----------------------------------
 * `offline` is easy — the stream is gone and everybody notices. `blind` is the
 * expensive one: RTSP is up, frames are arriving, the tile looks green, and the
 * detector has not kept up for an hour, so nothing has been analysed. A shop
 * running blind believes it is covered. That belief is what they paid for and
 * it is the thing this product must never sell them falsely, so a stream whose
 * measured fps is below what its rules need is called out even though the
 * picture is fine.
 *
 * `unknown` exists for the same reason `UNAVAILABLE` exists on a device: a
 * camera that has never produced a frame has not been proved healthy, and
 * calling it `ok` because nothing has failed yet is the guess rule 3 bans.
 */

import type { CameraHealth, CameraReport, CameraVerdict } from './types';

export interface HealthOptions {
  /** Epoch ms to judge against. Injected; nothing here reads a host clock. */
  readonly now: number;
  /** Older than this and the stream is offline however healthy it looked. */
  readonly offlineAfterMs?: number;
  /** Older than this and it is degraded but probably still recording. */
  readonly staleAfterMs?: number;
  /** Fraction of `requiredFps` below which the detector is not keeping up. */
  readonly fpsFloor?: number;
  /** Inference slower than this means frames are being dropped to keep up. */
  readonly inferenceCeilingMs?: number;
}

export const DEFAULT_OFFLINE_AFTER_MS = 120_000;
export const DEFAULT_STALE_AFTER_MS = 20_000;
export const DEFAULT_FPS_FLOOR = 0.7;
export const DEFAULT_INFERENCE_CEILING_MS = 250;

export function judgeCamera(report: CameraReport, options: HealthOptions): CameraHealth {
  const offlineAfter = options.offlineAfterMs ?? DEFAULT_OFFLINE_AFTER_MS;
  const staleAfter = options.staleAfterMs ?? DEFAULT_STALE_AFTER_MS;
  const fpsFloor = options.fpsFloor ?? DEFAULT_FPS_FLOOR;
  const inferenceCeiling = options.inferenceCeilingMs ?? DEFAULT_INFERENCE_CEILING_MS;

  const ageMs = report.lastFrameAt === null ? null : Math.max(0, options.now - report.lastFrameAt);

  let verdict: CameraVerdict;
  let reason: string;

  if (report.rtspReachable === false) {
    verdict = 'offline';
    reason =
      'the RTSP stream refused a connection. Check the camera has power and that ' +
      'its credentials have not been changed on the NVR.';
  } else if (ageMs === null) {
    verdict = 'unknown';
    reason =
      'this camera has never delivered a frame to the vision box, so nothing about ' +
      'it has been proved. It is not being analysed.';
  } else if (ageMs >= offlineAfter) {
    verdict = 'offline';
    reason = `no frame for ${Math.round(ageMs / 1000)} s. Nothing on this camera is being analysed.`;
  } else if (report.fps !== null && report.fps < report.requiredFps * fpsFloor) {
    verdict = 'blind';
    reason =
      `frames are arriving but only ${round(report.fps, 1)} of the ${report.requiredFps} fps ` +
      'the rules need. The picture looks fine and items are being missed.';
  } else if (report.inferenceMs !== null && report.inferenceMs > inferenceCeiling) {
    verdict = 'blind';
    reason =
      `the detector is taking ${Math.round(report.inferenceMs)} ms a frame, so frames are ` +
      'being dropped to keep up. Fewer cameras on this box, or a smaller model.';
  } else if (ageMs >= staleAfter) {
    verdict = 'degraded';
    reason = `the last frame is ${Math.round(ageMs / 1000)} s old. The link is unreliable.`;
  } else if (report.fps === null) {
    verdict = 'degraded';
    reason = 'frames are arriving but the rate has not been measured yet.';
  } else {
    verdict = 'ok';
    reason = `${round(report.fps, 1)} fps, last frame ${Math.round(ageMs / 1000)} s ago.`;
  }

  return { ...report, verdict, reason, ageMs };
}

export interface CameraRollup {
  readonly cameras: readonly CameraHealth[];
  readonly ok: number;
  readonly degraded: number;
  readonly blind: number;
  readonly offline: number;
  readonly unknown: number;
  /** True when at least one camera is not analysing. Drives the red banner. */
  readonly anyNotAnalysing: boolean;
}

/** Worst first: the list is a work queue, not an inventory. */
const VERDICT_ORDER: Readonly<Record<CameraVerdict, number>> = {
  offline: 0,
  blind: 1,
  unknown: 2,
  degraded: 3,
  ok: 4,
};

export function rollupCameras(
  reports: readonly CameraReport[],
  options: HealthOptions,
): CameraRollup {
  const cameras = reports
    .map((report) => judgeCamera(report, options))
    .sort(
      (a, b) =>
        VERDICT_ORDER[a.verdict] - VERDICT_ORDER[b.verdict] ||
        a.siteId.localeCompare(b.siteId) ||
        a.name.localeCompare(b.name),
    );
  const count = (verdict: CameraVerdict): number =>
    cameras.filter((camera) => camera.verdict === verdict).length;
  const offline = count('offline');
  const blind = count('blind');
  const unknown = count('unknown');
  return {
    cameras,
    ok: count('ok'),
    degraded: count('degraded'),
    blind,
    offline,
    unknown,
    anyNotAnalysing: offline + blind + unknown > 0,
  };
}

/**
 * The cameras a site's incident numbers should be read with caution against.
 *
 * A branch with two blind cameras reporting few incidents is not a clean
 * branch. The feed uses this to caption a suspiciously quiet site rather than
 * letting the owner conclude the wrong thing from a low number.
 */
export function sitesNotFullyCovered(rollup: CameraRollup): readonly string[] {
  const bad = new Set<string>();
  for (const camera of rollup.cameras) {
    if (camera.verdict !== 'ok' && camera.verdict !== 'degraded') {
      bad.add(camera.siteId);
    }
  }
  return [...bad].sort();
}

function round(value: number, decimals: number): number {
  const factor = 10 ** decimals;
  return Math.round(value * factor) / factor;
}
