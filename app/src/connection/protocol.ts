/**
 * The wire format, one file, matched line for line against the hub.
 *
 * The authority is `hub/veyviz_agent/api.py` -- `ApiModule.message` and
 * `ApiModule._handle_op`. This module exists so that when that file changes,
 * exactly one file on this side has to change with it, and a screen never
 * builds a frame by hand.
 *
 * The hub's shape, for reference:
 *
 *   app  -> {"id": 7, "op": "command", "key": "sw_bed1.relay1", "state": true}
 *   hub  -> {"ok": true, "op": "command", "key": "...", "value": true,
 *            "available": true, "id": 7}
 *   hub  -> {"op": "state", "key": "sw_bed1.relay1", "value": true,
 *            "available": true}          (unsolicited, no id)
 *   hub  -> {"op": "notification", "message": "...", ...}
 *
 * Note the asymmetry the decoder has to handle: a *reply* carries the `id` the
 * app sent, and a *push* has no `id` at all. Correlating on anything else --
 * on `op`, say -- would let an unsolicited `state` push satisfy a pending
 * `state` request, which is how a stale value ends up presented as the answer
 * to a question the user just asked.
 */

import type { EntityState, HubNotification } from './types';

/** Every REST route hangs off this. Mirrors `API_ROOT` in the hub. */
export const API_ROOT = '/api/v1';

/** Ops the app sends. */
export type ClientOp =
  | 'hello'
  | 'ping'
  | 'subscribe'
  | 'unsubscribe'
  | 'command'
  | 'state'
  | 'snapshot';

export interface ClientMessage {
  id?: number;
  op: ClientOp;
  [field: string]: unknown;
}

/** A reply to something the app asked, correlated by `id`. */
export interface ReplyMessage {
  readonly kind: 'reply';
  readonly id: number;
  readonly ok: boolean;
  readonly op: string | null;
  readonly error: string | null;
  readonly body: Readonly<Record<string, unknown>>;
}

/** An unsolicited state push. */
export interface StatePushMessage {
  readonly kind: 'state';
  readonly key: string;
  readonly state: EntityState;
}

/** An unsolicited notification. */
export interface NotificationMessage {
  readonly kind: 'notification';
  readonly notification: HubNotification;
}

/**
 * Something the app could not classify.
 *
 * Kept as a case rather than thrown away: a hub one version ahead will send ops
 * this build has never heard of, and an app that treats that as a protocol
 * error disconnects itself from a house that is working fine.
 */
export interface UnknownMessage {
  readonly kind: 'unknown';
  readonly raw: unknown;
}

export type ServerMessage =
  | ReplyMessage
  | StatePushMessage
  | NotificationMessage
  | UnknownMessage;

/** JSON that is definitely an object, or `null`. */
function asObject(raw: unknown): Record<string, unknown> | null {
  if (raw === null || typeof raw !== 'object' || Array.isArray(raw)) {
    return null;
  }
  return raw as Record<string, unknown>;
}

/**
 * Read one entity state off a hub payload.
 *
 * `available` is taken from the hub when the hub sent it and derived from
 * `value !== null` only as a fallback, exactly as `encode_state()` computes it.
 * The fallback never *upgrades* a value: a payload that says
 * `{"value": 3, "available": false}` stays unavailable, because the hub knows
 * something about that reading the app does not.
 */
export function readEntityState(payload: Record<string, unknown>): EntityState {
  const raw = payload['value'];
  const value =
    raw === null ||
    typeof raw === 'string' ||
    typeof raw === 'number' ||
    typeof raw === 'boolean'
      ? raw
      : null;
  const stated = payload['available'];
  const available = typeof stated === 'boolean' ? stated : value !== null;
  // A value the hub could not represent cannot be available, whatever the flag
  // said. Rule 3: never a guess.
  return { value, available: available && value !== null };
}

/** Decode one text frame from the hub. Never throws. */
export function decodeServerMessage(text: string): ServerMessage {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return { kind: 'unknown', raw: text };
  }
  const payload = asObject(parsed);
  if (payload === null) {
    return { kind: 'unknown', raw: parsed };
  }

  const op = typeof payload['op'] === 'string' ? (payload['op'] as string) : null;
  const id = payload['id'];

  if (typeof id === 'number') {
    const error =
      typeof payload['error'] === 'string' ? (payload['error'] as string) : null;
    return {
      kind: 'reply',
      id,
      ok: payload['ok'] === true,
      op,
      error,
      body: payload,
    };
  }

  if (op === 'state' && typeof payload['key'] === 'string') {
    return {
      kind: 'state',
      key: payload['key'] as string,
      state: readEntityState(payload),
    };
  }

  if (op === 'notification') {
    const { op: _op, ...rest } = payload;
    return { kind: 'notification', notification: rest as HubNotification };
  }

  return { kind: 'unknown', raw: payload };
}

/**
 * Read the `states` map out of a `subscribe` or `snapshot` reply.
 *
 * The hub sends `{"states": {"sw_bed1.relay1": {"value": true,
 * "available": true}, ...}}`.
 */
export function readStatesMap(
  body: Record<string, unknown>,
): Map<string, EntityState> {
  const out = new Map<string, EntityState>();
  const states = asObject(body['states']);
  if (states === null) {
    return out;
  }
  for (const [key, raw] of Object.entries(states)) {
    const entry = asObject(raw);
    if (entry !== null) {
      out.set(key, readEntityState(entry));
    }
  }
  return out;
}

/** Encode one client frame. */
export function encodeClientMessage(message: ClientMessage): string {
  return JSON.stringify(message);
}

/**
 * Is `key` shaped like an entity key the hub will accept?
 *
 * Exactly one dot, non-empty either side -- `ApiModule.control` rejects
 * anything else with a 400. Checking it here means a malformed key never
 * reaches the wire, so it cannot be counted as a served command and cannot show
 * up in the hub's rejection counter as if a stranger had tried something.
 */
export function isEntityKey(key: unknown): key is string {
  if (typeof key !== 'string') {
    return false;
  }
  const dot = key.indexOf('.');
  return dot > 0 && dot === key.lastIndexOf('.') && dot < key.length - 1;
}

/** Split `device.entity` into its two halves. */
export function splitEntityKey(key: string): { device: string; entity: string } {
  const dot = key.indexOf('.');
  return { device: key.slice(0, dot), entity: key.slice(dot + 1) };
}
