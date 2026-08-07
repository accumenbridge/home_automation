/**
 * A {@link ShellCommand} into a call on the client. **One door.**
 *
 * Every tile, pill, slider and confirm dialogue in the shell ends up here, and
 * this file's entire job is to hand the intent to `VeyvizClient`, which hands
 * it to `ConnectionManager.command`, which is the single place that can decide
 * a command is undeliverable and discard it. `src/api/rest.ts` refuses to send
 * a command over HTTP for the same reason: a second path would be a path with
 * no gate in front of it.
 *
 * NOTHING IS QUEUED, AND NOTHING IS RETRIED
 * -----------------------------------------
 * A rejected command comes back as a rejected promise and the screen says so
 * in the words the core catalogue uses -- which promise twice: that nothing
 * happened, and that nothing is going to happen later. A batch stops at the
 * first failure and reports what it did send, because "switch everything off"
 * that silently half-worked is worse than one that says which half.
 */

import type { VeyvizClient } from '../../api/client';
import type { CommandResult } from '../../connection/commandGate';
import { BadCommandError, ControlUnavailableError } from '../../connection/errors';
import { st } from '../../components/i18n';
import type { ControlView, ShellCommand } from './types';

/** What a batch actually managed to do. */
export interface DispatchOutcome {
  readonly sent: readonly CommandResult[];
  /** The command that failed, if one did. */
  readonly failed: ShellCommand | null;
  readonly error: unknown;
}

/** Send one command. Rejects rather than swallowing, so the screen can speak. */
export async function dispatch(
  client: VeyvizClient,
  command: ShellCommand,
): Promise<CommandResult[]> {
  switch (command.kind) {
    case 'switch':
      return [await client.setSwitch(command.key, command.on)];
    case 'number':
      return [await client.setNumber(command.key, command.value)];
    case 'button':
      return [await client.pressButton(command.key)];
    case 'climate': {
      const fields: Record<string, unknown> = {};
      if (command.power !== undefined) fields['state'] = command.power;
      if (command.mode !== undefined) fields['mode'] = command.mode;
      if (command.setpointC !== undefined) fields['setpoint_c'] = command.setpointC;
      if (command.fan !== undefined) fields['fan'] = command.fan;
      return [await client.command(command.key, fields)];
    }
    case 'post': {
      // Returns no CommandResult because nothing was commanded: the hub
      // recorded a decision. The caller reloads the document to see it.
      await client.rest.post(command.path, command.body ?? {});
      return [];
    }
    case 'batch': {
      const results: CommandResult[] = [];
      for (const child of command.commands) {
        results.push(...(await dispatch(client, child)));
      }
      return results;
    }
    default:
      // `kind` is exhausted above; this is the upgrade case, where a newer
      // screen hands an older dispatcher something it does not know. It is a
      // programming error, not a connection one, so it is not retryable and it
      // never reaches a customer as "try again".
      throw new BadCommandError(String((command as { kind: string }).kind));
  }
}

/**
 * Send what a control asks for, refusing a disabled one.
 *
 * The refusal is not decoration. A disabled control is disabled because the
 * link cannot carry a command right now, and a code path that could send one
 * anyway -- a stale closure, a double tap that lands after the link drops -- is
 * how a light comes on ten minutes later by itself.
 */
export async function dispatchControl(
  client: VeyvizClient,
  view: ControlView,
): Promise<CommandResult[]> {
  if (!view.enabled || view.command === null) {
    throw new ControlUnavailableError(view.disabledReason ?? st('control.disabled'));
  }
  return dispatch(client, view.command);
}

/** A batch that reports how far it got rather than failing silently. */
export async function dispatchBatch(
  client: VeyvizClient,
  commands: readonly ShellCommand[],
): Promise<DispatchOutcome> {
  const sent: CommandResult[] = [];
  for (const command of commands) {
    try {
      sent.push(...(await dispatch(client, command)));
    } catch (error) {
      return { sent, failed: command, error };
    }
  }
  return { sent, failed: null, error: null };
}
