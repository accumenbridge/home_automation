/**
 * Reading the wire, once.
 *
 * Every reader in this app -- the house endpoints in `src/api/client.ts`, the
 * hub's shell snapshot in `src/screens/shell/parse.ts`, and the Business
 * endpoints in `src/business/api.ts` -- takes `unknown` and returns a value of
 * the declared type whatever arrives. That is a product requirement, not a
 * habit: a hub upgraded ahead of the app must not blank a customer's screen,
 * and an app upgraded ahead of a hub must not crash on a field the hub does
 * not send yet.
 *
 * WHY THIS FILE EXISTS
 * --------------------
 * All three had their own private copy of these eight functions. Three copies
 * of a total function look harmless, and this set was not: `asNullableString`
 * returned `null` for an empty string in two of them and `''` in the third, so
 * `room: ""` from the hub rendered as "Unknown" on the Rooms screen and as an
 * empty label on the diagnostics screen, from the same byte on the wire. That
 * is the whole failure mode of a duplicated coercion layer -- it does not
 * break, it disagrees.
 *
 * The consumer shell and the Business shell are two shells over one codebase,
 * not two apps. Anything that decides what a byte on the wire *means* belongs
 * in one place, and this is it.
 *
 * TWO RULES THESE ENCODE
 * ----------------------
 * 1. **A missing number is `null`, never `0`.** Zero is a measurement. A
 *    dashboard that averages a missing reading as zero is quietly wrong and
 *    stays wrong; see rule 3 in `docs/architecture.md`.
 * 2. **An empty string is absence, not a value.** `""` from the hub means the
 *    field was not filled in. Rendering it as a blank label produces a screen
 *    that looks broken and a bug nobody reports.
 */

/** An object, or an empty one. Arrays and `null` are not records. */
export function asRecord(value: unknown): Record<string, unknown> {
  if (value === null || typeof value !== 'object' || Array.isArray(value)) {
    return {};
  }
  return value as Record<string, unknown>;
}

export function asArray(value: unknown): unknown[] {
  return Array.isArray(value) ? value : [];
}

export function asString(value: unknown, fallback = ''): string {
  return typeof value === 'string' ? value : fallback;
}

/** A string, or `null` -- and `""` is `null`. See rule 2 above. */
export function asNullableString(value: unknown): string | null {
  return typeof value === 'string' && value.length > 0 ? value : null;
}

export function asNumber(value: unknown, fallback: number): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : fallback;
}

/** A finite number, or `null`. `NaN` and `Infinity` are not numbers here. */
export function asNullableNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

export function asBoolean(value: unknown, fallback = false): boolean {
  return typeof value === 'boolean' ? value : fallback;
}

/**
 * `true`, `false` or `null` -- where `null` is "the hub could not say".
 *
 * Accepts the ESPHome-flavoured `"on"` / `"off"` spellings as well as real
 * booleans, because the hub forwards some entity states as their string form.
 */
export function asTriState(value: unknown): boolean | null {
  if (typeof value === 'boolean') {
    return value;
  }
  if (typeof value === 'string') {
    if (value === 'on' || value === 'true') return true;
    if (value === 'off' || value === 'false') return false;
  }
  return null;
}

/** Only the numeric entries of a map, keyed as they arrived. */
export function asNumberRecord(value: unknown): Record<string, number> {
  const out: Record<string, number> = {};
  for (const [key, raw] of Object.entries(asRecord(value))) {
    if (typeof raw === 'number' && Number.isFinite(raw)) {
      out[key] = raw;
    }
  }
  return out;
}

/**
 * Epoch milliseconds from whatever the wire sent.
 *
 * The hub sends ISO 8601; the vision box sends unix seconds (`wall_ts` in
 * `edge-vision/pipeline/events.py`). Both arrive in this app, and a seconds
 * value interpreted as milliseconds puts an incident in January 1970 -- the
 * kind of bug that only ever shows up on a customer's screen.
 */
export function asEpochMs(value: unknown): number {
  if (typeof value === 'number' && Number.isFinite(value)) {
    // Anything below this is not a plausible millisecond timestamp in this
    // decade; treat it as seconds.
    return value < 1e11 ? Math.round(value * 1000) : Math.round(value);
  }
  if (typeof value === 'string') {
    const parsed = Date.parse(value);
    if (Number.isFinite(parsed)) {
      return parsed;
    }
  }
  return 0;
}

/**
 * One of a known set, or a stated fallback.
 *
 * Used for every enum the hub sends. The fallback is always the *cautious*
 * member -- `new` for an incident status, `unpriced` for a rupee basis -- so a
 * value this build has never heard of under-claims rather than over-claims.
 */
export function asOneOf<T extends string>(
  value: unknown,
  known: readonly T[],
  fallback: T,
): T {
  return known.includes(value as T) ? (value as T) : fallback;
}
