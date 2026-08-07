/**
 * The one HTTP primitive, with a deadline that is enforced by the injected
 * clock rather than by the platform.
 *
 * React Native's `fetch` has no timeout. A probe against an IP that used to be
 * the hub and is now a printer does not fail -- it sits in SYN_SENT until the
 * OS gives up, which on Android is tens of seconds. The customer sees a spinner
 * and the app never gets round to trying the cloud. So every request here
 * races a timer, and the timer comes from {@link Clock} so a test can expire it
 * without waiting.
 *
 * `AbortController` is used *as well*, when the platform has one, so the socket
 * is actually released rather than merely ignored. It is not relied upon: it is
 * absent on some older RN JS engines, and a timeout that only works on new
 * phones is not a timeout.
 */

import type { Clock } from './clock';
import { HttpError } from './errors';
import type { FetchLike, FetchRequestInit } from './types';

export interface JsonRequest {
  url: string;
  method?: string;
  body?: unknown;
  token?: string | null;
  timeoutMs: number;
  clock: Clock;
  fetchImpl: FetchLike;
}

export interface JsonResult {
  readonly status: number;
  readonly ok: boolean;
  readonly body: Record<string, unknown>;
  /** Round trip on the injected clock. */
  readonly roundTripMs: number;
}

/** A timeout that fired. Distinguished from a refusal so callers can tell. */
export class RequestTimeout extends HttpError {
  constructor(url: string, timeoutMs: number) {
    super(0, `no answer from ${url} within ${timeoutMs} ms`);
  }
}

function makeAbort(): { signal?: unknown; abort: () => void } {
  const Ctor = (globalThis as { AbortController?: new () => AbortController })
    .AbortController;
  if (typeof Ctor !== 'function') {
    return { abort: () => undefined };
  }
  const controller = new Ctor();
  return {
    signal: controller.signal,
    abort: () => {
      try {
        controller.abort();
      } catch {
        // Aborting an already-finished request is not an error.
      }
    },
  };
}

/**
 * One JSON request, with a hard deadline.
 *
 * Resolves with the decoded body for any HTTP status -- including 4xx, whose
 * body the hub fills with a useful `error` string. It rejects only when there
 * was no usable answer at all: a timeout, a transport failure, or a body that
 * is not JSON.
 */
export async function requestJson(request: JsonRequest): Promise<JsonResult> {
  const { url, clock, fetchImpl, timeoutMs } = request;
  const startedAt = clock.now();
  const abort = makeAbort();

  const init: FetchRequestInit = {
    method: request.method ?? 'GET',
    headers: {
      Accept: 'application/json',
      ...(request.body !== undefined ? { 'Content-Type': 'application/json' } : {}),
      ...(request.token ? { Authorization: `Bearer ${request.token}` } : {}),
    },
  };
  if (request.body !== undefined) {
    init.body = JSON.stringify(request.body);
  }
  if (abort.signal !== undefined) {
    init.signal = abort.signal;
  }

  let timer: ReturnType<Clock['setTimeout']> | null = null;
  const timeout = new Promise<never>((_resolve, reject) => {
    timer = clock.setTimeout(() => {
      abort.abort();
      reject(new RequestTimeout(url, timeoutMs));
    }, timeoutMs);
  });

  try {
    const response = await Promise.race([fetchImpl(url, init), timeout]);
    const text = await response.text();
    let body: Record<string, unknown> = {};
    if (text.length > 0) {
      try {
        const parsed: unknown = JSON.parse(text);
        if (parsed !== null && typeof parsed === 'object' && !Array.isArray(parsed)) {
          body = parsed as Record<string, unknown>;
        }
      } catch {
        throw new HttpError(response.status, `${url} did not answer with JSON`);
      }
    }
    return {
      status: response.status,
      ok: response.ok,
      body,
      roundTripMs: clock.now() - startedAt,
    };
  } catch (error) {
    if (error instanceof HttpError) {
      throw error;
    }
    throw new HttpError(0, error instanceof Error ? error.message : String(error));
  } finally {
    if (timer !== null) {
      clock.clearTimeout(timer);
    }
  }
}
