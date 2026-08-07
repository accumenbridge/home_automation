/**
 * Where the five screens get their document.
 *
 * Reads go over REST, exactly as `src/api/client.ts` says they should: they are
 * page loads, they are cacheable by the caller, and keeping them off the
 * control socket means a slow Guardian fetch cannot sit in front of a tap.
 * Live *state* still arrives on the socket and lands in the manager's cache --
 * a room card reads a switch's position from there, not from here.
 *
 * ONE ENDPOINT, NOT SIX
 * ---------------------
 * `GET /app/shell` returns the module snapshots the hub already builds --
 * `HouseState.snapshot()`, `TariffModule.snapshot()`, `EnergyModule.snapshot()`,
 * `SuggestModule.snapshot()`, `VitalsModule.report()`,
 * `GuardianModule.snapshot()` -- under one key each. Six round trips over a
 * cloud tunnel to paint one screen is four seconds on a bad connection, and the
 * screens are useless until all six have landed anyway.
 *
 * **That endpoint does not exist on the hub yet.** The parsers are written
 * against the shapes those methods return today, and {@link
 * RestShellDataSource} degrades to a document of empty sections rather than an
 * error page while it is missing -- see the report's `wiring_needed`. Nothing
 * in this folder invents a figure to fill the gap.
 */

import type { VeyvizClient } from '../../api/client';
import type { Alert } from '../../api/types';
import { emptyShellData, parseShellData } from './parse';
import type { ShellData } from './types';

/** The hub path the shell document comes from. */
export const SHELL_PATH = '/app/shell';

export interface ShellDataSource {
  /** Fetch the whole document. Rejects only on a transport failure. */
  load(): Promise<ShellData>;
}

export class RestShellDataSource implements ShellDataSource {
  private readonly client: VeyvizClient;

  constructor(client: VeyvizClient) {
    this.client = client;
  }

  async load(): Promise<ShellData> {
    const [body, alerts] = await Promise.all([
      this.client.rest.get(SHELL_PATH),
      this.loadAlerts(),
    ]);
    return parseShellData(body['shell'] ?? body, alerts);
  }

  /**
   * Alerts are a separate, older endpoint and they are the one part of the
   * screen that must survive the rest failing: "needs attention" is where a
   * leak shows up.
   */
  private async loadAlerts(): Promise<Alert[]> {
    try {
      return await this.client.alerts();
    } catch {
      return [];
    }
  }
}

/**
 * A source that returns a document handed to it.
 *
 * Used by the tests and by the "what will this look like in Malayalam" preview.
 * It is in `src/` rather than in the test folder because a preview of a real
 * screen with real data is worth having in the app itself.
 */
export class StaticShellDataSource implements ShellDataSource {
  private readonly data: ShellData;

  constructor(data: ShellData = emptyShellData()) {
    this.data = data;
  }

  async load(): Promise<ShellData> {
    return this.data;
  }
}
