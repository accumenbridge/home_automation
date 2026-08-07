/**
 * REST, for everything that is not control.
 *
 * Entities, diagnostics, alerts, provisioning. Things a person reads, or does
 * once, on a screen where a hundred milliseconds either way is invisible.
 *
 * THIS CLIENT REFUSES TO SEND A CONTROL COMMAND
 * ---------------------------------------------
 * The hub does expose `POST /api/v1/command`, and it is genuinely useful --
 * an installer up a ladder has curl and nothing else. The app must not use it,
 * and {@link RestClient} raises {@link ControlPathViolationError} rather than
 * merely documenting that.
 *
 * The reason is the no-queue rule. Every control command in this app goes
 * through {@link ConnectionManager.command} and therefore through
 * `CommandGate`, which is the single place that decides a command cannot be
 * delivered and discards it. A screen that could reach the hub over HTTP would
 * be a second control path, with its own timeout behaviour, its own retry
 * semantics (`fetch` on a flaky link is exactly the thing that quietly retries)
 * and no gate in front of it. One door, or the rule is not a rule.
 *
 * It is also slower and it is not always available: over the tunnel a POST is a
 * fresh TLS handshake, and the WebSocket is already open.
 */

import { requestJson, type JsonResult } from '../connection/http';
import { ControlPathViolationError, HttpError } from '../connection/errors';
import type { Clock } from '../connection/clock';
import type { Endpoint, FetchLike } from '../connection/types';

export interface RestClientOptions {
  /**
   * The endpoint to use, read at call time.
   *
   * A function rather than a value because the active path changes underneath
   * this client: the app can be promoted from the tunnel to the LAN mid-screen,
   * and a REST client holding a stale base URL would keep talking to the cloud
   * long after the LAN came back.
   */
  readonly endpoint: () => Endpoint | null;
  readonly token: string | null;
  readonly clock: Clock;
  readonly fetchImpl: FetchLike;
  readonly timeoutMs?: number;
}

/**
 * Read timeout for REST.
 *
 * Longer than the control path's, because these are not taps. A diagnostics
 * page that takes two seconds over a tunnel is fine; a light that does is not.
 */
export const DEFAULT_REST_TIMEOUT_MS = 8000;

export class RestClient {
  private readonly options: RestClientOptions;

  constructor(options: RestClientOptions) {
    this.options = options;
  }

  get(path: string): Promise<Record<string, unknown>> {
    return this.call('GET', path);
  }

  post(path: string, body?: unknown): Promise<Record<string, unknown>> {
    return this.call('POST', path, body);
  }

  put(path: string, body?: unknown): Promise<Record<string, unknown>> {
    return this.call('PUT', path, body);
  }

  delete(path: string): Promise<Record<string, unknown>> {
    return this.call('DELETE', path);
  }

  /** The full URL a path would resolve to. Exposed for diagnostics screens. */
  urlFor(path: string): string {
    const endpoint = this.options.endpoint();
    if (endpoint === null) {
      throw new HttpError(0, 'no connection to the hub');
    }
    return `${endpoint.httpUrl}${path.startsWith('/') ? path : `/${path}`}`;
  }

  private async call(
    method: string,
    path: string,
    body?: unknown,
  ): Promise<Record<string, unknown>> {
    assertNotControl(method, path);
    const url = this.urlFor(path);
    const result: JsonResult = await requestJson({
      url,
      method,
      body,
      token: this.options.token,
      timeoutMs: this.options.timeoutMs ?? DEFAULT_REST_TIMEOUT_MS,
      clock: this.options.clock,
      fetchImpl: this.options.fetchImpl,
    });
    if (!result.ok || result.body['ok'] === false) {
      const message =
        typeof result.body['error'] === 'string'
          ? (result.body['error'] as string)
          : `${method} ${path} failed with ${result.status}`;
      throw new HttpError(result.status, message);
    }
    return result.body;
  }
}

/**
 * The enforcement point. Exported so the test names it directly.
 *
 * Checks the path rather than trusting the caller's intent, and checks it after
 * normalisation, so `/command`, `command`, `/api/v1/command` and
 * `/command?x=1` are all the same refusal.
 */
export function assertNotControl(method: string, path: string): void {
  const clean = path.split('?', 1)[0] ?? '';
  const withoutRoot = clean.replace(/^\/api\/v1/, '');
  const segments = withoutRoot.split('/').filter((part) => part.length > 0);
  if (segments[0] === 'command') {
    throw new ControlPathViolationError(
      `refusing to send ${method} ${path} over REST. Control goes through ` +
        'ConnectionManager.command, which is the only place that can decide a ' +
        'command is undeliverable and discard it. A second control path is a ' +
        'path with no gate in front of it.',
    );
  }
}
