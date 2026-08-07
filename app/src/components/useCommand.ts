/**
 * Pressing a control, and saying what happened.
 *
 * One hook, used by every screen, so that the answer to "what does the customer
 * see when a command fails" is written once. The answer is the core
 * catalogue's, and it says two things every time: nothing happened, and nothing
 * is going to happen later. That second half is not padding -- the app really
 * does discard undeliverable commands, and a customer who assumes it is queued
 * is a customer who stops trusting the house the next time a light comes on by
 * itself. It never will; the words have to earn that.
 *
 * There is no retry in here, and there must never be one. `commandGate.ts` is
 * the whole product's promise about that; a hook that quietly re-sent on a
 * flaky link would break the promise from above without touching the file that
 * makes it.
 */

import { useCallback, useRef, useState } from 'react';
import { ConnectionError } from '../connection/errors';
import { dispatchControl } from '../screens/shell/dispatch';
import type { VeyvizClient } from '../api/client';
import type { ControlView } from '../screens/shell/types';
import { st } from './i18n';

export interface CommandFeedback {
  /** The control currently in flight, by id. `null` when idle. */
  readonly pending: string | null;
  /** What to show the customer, already translated. `null` when nothing. */
  readonly message: string | null;
  readonly failed: boolean;
  run(view: ControlView): Promise<void>;
  clear(): void;
}

/** Turn any thrown thing into a sentence the customer can act on. */
export function messageFor(error: unknown, name?: string): string {
  if (error instanceof ConnectionError) {
    if (error.code === 'offline' && name !== undefined) {
      // Names the control, so a customer with two fans knows which one.
      return st('control.discarded', { name });
    }
    return st(error.messageKey);
  }
  return st('error.http');
}

export function useCommandRunner(client: VeyvizClient | null): CommandFeedback {
  const [pending, setPending] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  // Guards against a second tap while the first is in flight. Not a queue: the
  // second tap is dropped, not remembered.
  const inFlight = useRef<string | null>(null);

  const run = useCallback(
    async (view: ControlView): Promise<void> => {
      if (client === null || inFlight.current !== null) {
        return;
      }
      if (!view.enabled) {
        setFailed(true);
        setMessage(view.disabledReason ?? st('control.disabled'));
        return;
      }
      inFlight.current = view.id;
      setPending(view.id);
      setMessage(null);
      setFailed(false);
      try {
        await dispatchControl(client, view);
        setMessage(st('control.sent'));
        setFailed(false);
      } catch (error) {
        setMessage(messageFor(error, view.label));
        setFailed(true);
      } finally {
        inFlight.current = null;
        setPending(null);
      }
    },
    [client],
  );

  const clear = useCallback(() => {
    setMessage(null);
    setFailed(false);
  }, []);

  return { pending, message, failed, run, clear };
}
