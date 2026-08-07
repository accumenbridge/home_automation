/**
 * The two hooks the shell needs, and no store.
 *
 * WHY THERE IS NO POLLING IN HERE
 * ------------------------------
 * Live state arrives on the WebSocket as pushes and lands in the connection
 * manager's cache; a screen that polled the house for a light's state would be
 * a screen that flattens a phone battery to learn something it is already being
 * told. So the document is fetched once when the app connects, again when the
 * customer pulls to refresh, and again when a hub notification says something
 * changed underneath it -- and never on a timer.
 *
 * WHY A FAILED LOAD KEEPS THE OLD DOCUMENT
 * ----------------------------------------
 * Because the old document is true. It is what the house said last time it was
 * heard from, and that is worth strictly more than an empty screen -- provided
 * the customer is told, which is what the offline banner and
 * `ConnectionStatus.canControl` are for. The one thing that must not happen is
 * controls staying live over stale state, and that is decided by the status,
 * not by this hook.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { VeyvizClient } from '../api/client';
import type { ConnectionStatus } from '../connection/types';
import { emptyShellData } from '../screens/shell/parse';
import { offlineStatus } from '../screens/shell/present';
import type { ShellDataSource } from '../screens/shell/source';
import type { ShellData } from '../screens/shell/types';

export function useConnectionStatus(client: VeyvizClient | null): ConnectionStatus {
  const [status, setStatus] = useState<ConnectionStatus>(() =>
    client === null ? offlineStatus() : client.status(),
  );
  useEffect(() => {
    if (client === null) {
      setStatus(offlineStatus());
      return;
    }
    setStatus(client.status());
    return client.onStatus(setStatus);
  }, [client]);
  return status;
}

export interface ShellDataState {
  readonly data: ShellData;
  readonly loading: boolean;
  /** The last failure, kept so a screen can say why nothing moved. */
  readonly error: unknown;
  reload(): void;
}

export function useShellData(
  source: ShellDataSource,
  client: VeyvizClient | null,
  status: ConnectionStatus,
): ShellDataState {
  const empty = useMemo(() => emptyShellData(), []);
  const [data, setData] = useState<ShellData>(empty);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<unknown>(null);
  // Guards a second load while one is in flight, and stops a resolved promise
  // writing state into an unmounted screen.
  const live = useRef(true);
  const inFlight = useRef(false);

  useEffect(() => {
    live.current = true;
    return () => {
      live.current = false;
    };
  }, []);

  const reload = useCallback(() => {
    if (inFlight.current) {
      return;
    }
    inFlight.current = true;
    setLoading(true);
    source
      .load()
      .then((loaded) => {
        if (live.current) {
          setData(loaded);
          setError(null);
        }
      })
      .catch((failure: unknown) => {
        // The previous document stays on screen. It is stale, and the banner
        // driven by `status` is what says so.
        if (live.current) {
          setError(failure);
        }
      })
      .finally(() => {
        inFlight.current = false;
        if (live.current) {
          setLoading(false);
        }
      });
  }, [source]);

  // Load when a link appears, and again whenever it comes back after a drop.
  const connected = status.state !== 'offline';
  useEffect(() => {
    if (connected) {
      reload();
    }
  }, [connected, reload]);

  // A hub notification means something the document describes has changed.
  useEffect(() => {
    if (client === null) {
      return;
    }
    return client.onNotification(() => reload());
  }, [client, reload]);

  return { data, loading, error, reload };
}
