/**
 * Failures, typed, so a screen can say something true about them.
 *
 * Every error here carries a `code` and a `retryable` flag. `retryable` means
 * "a human may press the button again", **not** "the app will press it again".
 * Nothing in this layer ever retries a control command on its own -- see
 * `commandGate.ts` for why that is the rule the whole product rests on.
 */

export type ErrorCode =
  | 'offline'
  | 'not-connected'
  | 'link-lost'
  | 'timeout'
  | 'rejected'
  | 'unauthorised'
  | 'device-offline'
  | 'no-such-entity'
  | 'bad-key'
  | 'protocol'
  | 'http'
  | 'control-path-violation';

export class ConnectionError extends Error {
  readonly code: ErrorCode;
  readonly retryable: boolean;
  /** i18n key a screen can render without re-deriving the reason. */
  readonly messageKey: string;

  constructor(
    code: ErrorCode,
    message: string,
    options: { retryable?: boolean; messageKey?: string; cause?: unknown } = {},
  ) {
    super(message);
    this.name = new.target.name;
    this.code = code;
    this.retryable = options.retryable ?? false;
    this.messageKey = options.messageKey ?? `error.${code}`;
    if (options.cause !== undefined) {
      (this as { cause?: unknown }).cause = options.cause;
    }
    Object.setPrototypeOf(this, new.target.prototype);
  }
}

/**
 * The app is offline and the command was **discarded**.
 *
 * The wording of the message is load-bearing: it tells the customer nothing
 * happened and nothing will happen later. A message that said "will retry"
 * would be describing a product we deliberately did not build.
 */
export class ControlUnavailableError extends ConnectionError {
  constructor(detail = 'not connected to the house') {
    super('offline', `command discarded: ${detail}. Nothing was sent, and nothing is queued.`, {
      retryable: true,
      messageKey: 'error.offline',
    });
  }
}

/**
 * The command never had a chance of being valid.
 *
 * Distinct from {@link ControlUnavailableError} because the customer's next
 * move is different: a malformed key is a bug in the app, not a connection they
 * can wait out, and telling them to try again would be a lie.
 */
export class BadCommandError extends ConnectionError {
  constructor(detail: string) {
    super('bad-key', `command discarded: ${detail}.`, { retryable: false });
  }
}

/** The socket went away with the command in flight. Not resent. */
export class LinkLostError extends ConnectionError {
  constructor(detail = 'the link closed') {
    super('link-lost', `command discarded: ${detail} before the hub answered.`, {
      retryable: true,
    });
  }
}

/** The hub did not answer inside the deadline. Not resent. */
export class CommandTimeoutError extends ConnectionError {
  constructor(timeoutMs: number) {
    super('timeout', `no answer from the hub within ${timeoutMs} ms; the command was discarded.`, {
      retryable: true,
      messageKey: 'error.timeout',
    });
  }
}

/** The hub answered, and the answer was no. */
export class HubRejectedError extends ConnectionError {
  readonly status: number;

  constructor(code: ErrorCode, status: number, message: string) {
    super(code, message, { retryable: code === 'device-offline', messageKey: `error.${code}` });
    this.status = status;
  }
}

/**
 * Somebody tried to send a control command down a path that does not enforce
 * the no-queue rule -- REST, typically.
 *
 * Control has exactly one door (`ConnectionManager.command`) so that the rule
 * has exactly one place to live. See `src/api/rest.ts`.
 */
export class ControlPathViolationError extends ConnectionError {
  constructor(detail: string) {
    super('control-path-violation', detail);
  }
}

/** A REST call failed. Never used for control. */
export class HttpError extends ConnectionError {
  readonly status: number;

  constructor(status: number, message: string) {
    super(status === 401 || status === 403 ? 'unauthorised' : 'http', message, {
      retryable: status >= 500 || status === 0,
      messageKey: status === 401 || status === 403 ? 'error.unauthorised' : 'error.http',
    });
    this.status = status;
  }
}

/**
 * Map a hub error body onto a typed error.
 *
 * The hub's control path answers 400 for a malformed key, 404 for an entity no
 * device published, and 503 for a device that is not connected. That last one
 * is the interesting one: it is the hub refusing to queue, for exactly the
 * reason this layer refuses to queue. It is retryable by a human and by nobody
 * else.
 */
export function hubError(body: Readonly<Record<string, unknown>>): ConnectionError {
  const message =
    typeof body['error'] === 'string' ? (body['error'] as string) : 'the hub refused the command';
  const status = typeof body['status'] === 'number' ? (body['status'] as number) : 0;

  if (message.includes('not connected')) {
    return new HubRejectedError('device-offline', 503, message);
  }
  if (message.startsWith('no entity') || message.startsWith('no device')) {
    return new HubRejectedError('no-such-entity', 404, message);
  }
  if (message.includes('unauthorised')) {
    return new HubRejectedError('unauthorised', 401, message);
  }
  if (message.startsWith('key must be')) {
    return new HubRejectedError('bad-key', 400, message);
  }
  return new HubRejectedError('rejected', status, message);
}
