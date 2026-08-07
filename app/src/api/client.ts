/**
 * One object the screens hold. Control over the socket, reads over REST.
 *
 * The split is not arbitrary and it is not a performance micro-optimisation:
 *
 * * **Control** goes down the WebSocket that is already open, through
 *   {@link ConnectionManager.command} and its gate. No handshake in front of
 *   the light coming on, and exactly one place where "this cannot be delivered"
 *   is decided.
 * * **Reads** -- the entity list, diagnostics, alerts, provisioning -- go over
 *   REST, because they are page loads, they are cacheable by the caller, and
 *   keeping them off the control socket means a slow diagnostics fetch cannot
 *   sit in front of a tap.
 * * **Live state** arrives on the socket as pushes and lands in the manager's
 *   {@link ConnectionManager.states}. Screens read from there, never by
 *   polling: polling a house for a light's state is how a phone's battery goes.
 */

import { ConnectionManager, type ConnectionManagerOptions } from '../connection/manager';
import type { CommandResult } from '../connection/commandGate';
import { systemClock, type Clock } from '../connection/clock';
import { platformFetch, platformWebSocketFactory } from '../connection/platform';
import { splitEntityKey } from '../connection/protocol';
import type {
  CachedEntityState,
  ConnectionStatus,
  Endpoint,
  NotificationListener,
  StatesListener,
  StatusListener,
  Unsubscribe,
} from '../connection/types';
import { RestClient } from './rest';
import type {
  Alert,
  AlertTier,
  DeviceHealth,
  DeviceProvisionRequest,
  Diagnostics,
  EntityDescriptor,
  Health,
  ProvisionStatus,
  ProvisionedDevice,
  SiteConfig,
} from './types';

export interface VeyvizClientOptions extends ConnectionManagerOptions {
  readonly restTimeoutMs?: number;
}

export class VeyvizClient {
  readonly connection: ConnectionManager;
  readonly rest: RestClient;
  private readonly clock: Clock;

  constructor(options: VeyvizClientOptions) {
    this.clock = options.clock ?? systemClock;
    this.connection = new ConnectionManager(options);
    this.rest = new RestClient({
      endpoint: () => this.connection.status().endpoint,
      token: options.token,
      clock: this.clock,
      fetchImpl: options.fetchImpl,
      timeoutMs: options.restTimeoutMs,
    });
  }

  // ------------------------------------------------------------- lifecycle

  start(): void {
    this.connection.start();
  }

  stop(): void {
    this.connection.stop();
  }

  /** Try to connect now. Foreground, or pull-to-refresh. */
  refresh(): void {
    this.connection.refresh();
  }

  // -------------------------------------------------------------- observing

  status(): ConnectionStatus {
    return this.connection.status();
  }

  onStatus(listener: StatusListener): Unsubscribe {
    return this.connection.onStatus(listener);
  }

  onStates(listener: StatesListener): Unsubscribe {
    return this.connection.onStates(listener);
  }

  onNotification(listener: NotificationListener): Unsubscribe {
    return this.connection.onNotification(listener);
  }

  /** One entity's last known reading. Never throws, never invents a value. */
  read(key: string): CachedEntityState {
    return this.connection.read(key);
  }

  endpoint(): Endpoint | null {
    return this.connection.status().endpoint;
  }

  /**
   * May a control widget be enabled right now?
   *
   * The single question a switch tile asks. False while offline, false while
   * connecting, false on a link whose heartbeat has stopped.
   */
  get canControl(): boolean {
    return this.connection.status().canControl;
  }

  // ---------------------------------------------------------------- control

  /** Raw command. Prefer the typed helpers below. */
  command(key: string, command: Readonly<Record<string, unknown>>): Promise<CommandResult> {
    return this.connection.command(key, command);
  }

  setSwitch(key: string, on: boolean): Promise<CommandResult> {
    return this.connection.command(key, { state: on });
  }

  /** `brightness` is 0..1, as the ESPHome native API takes it. */
  setLight(
    key: string,
    options: { on: boolean; brightness?: number },
  ): Promise<CommandResult> {
    const command: Record<string, unknown> = { state: options.on };
    if (options.brightness !== undefined) {
      command['brightness'] = clamp01(options.brightness);
    }
    return this.connection.command(key, command);
  }

  setNumber(key: string, value: number): Promise<CommandResult> {
    return this.connection.command(key, { state: value });
  }

  /** `position` is 0..1: 0 closed, 1 open. Gates and shutters. */
  setCover(key: string, position: number): Promise<CommandResult> {
    return this.connection.command(key, { position: clamp01(position) });
  }

  pressButton(key: string): Promise<CommandResult> {
    return this.connection.command(key, { press: true });
  }

  /** Ask the hub for every state again. Used on foreground. */
  resync(): Promise<void> {
    return this.connection.resync();
  }

  // ------------------------------------------------------------------ reads

  async entities(): Promise<EntityDescriptor[]> {
    const body = await this.rest.get('/entities');
    const entities = asRecord(body['entities']);
    return Object.entries(entities)
      .map(([key, kind]) => {
        const { device, entity } = splitEntityKey(key);
        return { key, device, entity, kind: String(kind) };
      })
      .sort((a, b) => a.key.localeCompare(b.key));
  }

  async alerts(): Promise<Alert[]> {
    const body = await this.rest.get('/alerts');
    const raw = Array.isArray(body['alerts']) ? (body['alerts'] as unknown[]) : [];
    return raw.map(readAlert);
  }

  async health(): Promise<Health> {
    const body = await this.rest.get('/health');
    return {
      status: asString(body['status'], 'ok'),
      site: asString(body['site'], ''),
      at: asNullableString(body['at']),
      devicesTotal: asNumber(body['devices_total'], 0),
      devicesConnected: asNumber(body['devices_connected'], 0),
      provisioned: body['provisioned'] === true,
    };
  }

  async diagnostics(): Promise<Diagnostics> {
    const body = await this.rest.get('/diagnostics');
    const devices = asRecord(body['devices']);
    const health: DeviceHealth[] = Object.entries(devices).map(([name, raw]) => {
      const record = asRecord(raw);
      return {
        name,
        connected: record['connected'] === true,
        connects: asNumber(record['connects'], 0),
        drops: asNumber(record['drops'], 0),
        lastDropReason: asNullableString(record['last_drop_reason']),
      };
    });
    const rows = body['store_rows'];
    return {
      site: asString(body['site'], ''),
      at: asNullableString(body['at']),
      devices: health.sort((a, b) => a.name.localeCompare(b.name)),
      entityCount: asNumber(body['entities'], 0),
      modules: asRecord(body['modules']),
      storeRows: rows === null || rows === undefined ? null : asNumberRecord(rows),
      sessions: asNumber(body['sessions'], 0),
      subscribers: asNumber(body['subscribers'], 0),
      commandsServed: asNumber(body['commands_served'], 0),
      requestsServed: asNumber(body['requests_served'], 0),
      rejected: asNumber(body['rejected'], 0),
    };
  }

  // ----------------------------------------------------------- provisioning

  async provisionStatus(): Promise<ProvisionStatus> {
    const body = await this.rest.get('/provision/status');
    return {
      provisioned: body['provisioned'] === true,
      site: asString(body['site'], ''),
      devices: asNumber(body['devices'], 0),
      tokenSet: body['token_set'] === true,
      firstRunWindowOpen: body['first_run_window_open'] === true,
    };
  }

  async provisionedDevices(): Promise<ProvisionedDevice[]> {
    const body = await this.rest.get('/provision/devices');
    const devices = asRecord(body['devices']);
    return Object.entries(devices)
      .map(([name, raw]) => readProvisionedDevice(name, asRecord(raw)))
      .sort((a, b) => a.name.localeCompare(b.name));
  }

  async addDevice(request: DeviceProvisionRequest): Promise<ProvisionedDevice> {
    const body = await this.rest.post('/provision/devices', {
      name: request.name,
      host: request.host,
      device_type: request.deviceType ?? 'unknown',
      room: request.room ?? null,
      ...(request.encryptionKey !== undefined
        ? { encryption_key: request.encryptionKey }
        : {}),
    });
    const record = asRecord(body['device']);
    return readProvisionedDevice(asString(record['name'], request.name), record);
  }

  async removeDevice(name: string): Promise<void> {
    await this.rest.delete(`/provision/devices/${encodeURIComponent(name)}`);
  }

  async site(): Promise<SiteConfig> {
    const body = await this.rest.get('/provision/site');
    const site = asRecord(body['site']);
    return {
      name: asNullableString(site['name']),
      lat: asNullableNumber(site['lat']),
      lon: asNullableNumber(site['lon']),
      timezone: asNullableString(site['timezone']),
      tariff: asNullableString(site['tariff']),
      billingCycle: asNullableString(site['billing_cycle']),
    };
  }

  async setSite(patch: Partial<SiteConfig>): Promise<SiteConfig> {
    const body: Record<string, unknown> = {};
    if (patch.name !== undefined) body['name'] = patch.name;
    if (patch.lat !== undefined) body['lat'] = patch.lat;
    if (patch.lon !== undefined) body['lon'] = patch.lon;
    if (patch.timezone !== undefined) body['timezone'] = patch.timezone;
    if (patch.tariff !== undefined) body['tariff'] = patch.tariff;
    if (patch.billingCycle !== undefined) body['billing_cycle'] = patch.billingCycle;
    await this.rest.put('/provision/site', body);
    return this.site();
  }

  /**
   * Set the site token.
   *
   * The hub refuses anything under sixteen characters, because it is the only
   * thing between the house and everyone else on the WiFi. The same floor is
   * checked here so an installer finds out before the round trip.
   */
  async setToken(token: string): Promise<void> {
    if (token.length < 16) {
      throw new Error(
        'a site token must be at least 16 characters -- it is the only thing ' +
          'between the house and anyone else on the WiFi',
      );
    }
    await this.rest.post('/provision/token', { token });
  }
}

/** Build a client with the platform's own `WebSocket` and `fetch`. */
export function createVeyvizClient(
  options: Omit<VeyvizClientOptions, 'webSocketFactory' | 'fetchImpl'> &
    Partial<Pick<VeyvizClientOptions, 'webSocketFactory' | 'fetchImpl'>>,
): VeyvizClient {
  return new VeyvizClient({
    ...options,
    webSocketFactory: options.webSocketFactory ?? platformWebSocketFactory(),
    fetchImpl: options.fetchImpl ?? platformFetch(),
  });
}

// ------------------------------------------------------------------ readers

function readAlert(raw: unknown): Alert {
  const record = asRecord(raw);
  const tier = asString(record['tier'], 'informational');
  return {
    type: asString(record['type'], 'unknown'),
    tier: (tier === 'safety' || tier === 'financial' ? tier : 'informational') as AlertTier,
    message: asString(record['message'], ''),
    at: asNullableString(record['at']),
    site: asNullableString(record['site']),
    room: asNullableString(record['room']),
    rupees: asNullableNumber(record['rupees']),
    detail: asRecord(record['detail']),
  };
}

function readProvisionedDevice(
  name: string,
  record: Record<string, unknown>,
): ProvisionedDevice {
  return {
    name,
    host: asString(record['host'], ''),
    deviceType: asString(record['device_type'], 'unknown'),
    room: asNullableString(record['room']),
    encryptionKeySet: record['encryption_key_set'] === true,
    addedAt: asNullableString(record['added_at']),
  };
}

function asRecord(value: unknown): Record<string, unknown> {
  if (value === null || typeof value !== 'object' || Array.isArray(value)) {
    return {};
  }
  return value as Record<string, unknown>;
}

function asNumberRecord(value: unknown): Record<string, number> {
  const out: Record<string, number> = {};
  for (const [key, raw] of Object.entries(asRecord(value))) {
    if (typeof raw === 'number') {
      out[key] = raw;
    }
  }
  return out;
}

function asString(value: unknown, fallback: string): string {
  return typeof value === 'string' ? value : fallback;
}

function asNullableString(value: unknown): string | null {
  return typeof value === 'string' ? value : null;
}

function asNumber(value: unknown, fallback: number): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : fallback;
}

function asNullableNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function clamp01(value: number): number {
  if (!Number.isFinite(value)) {
    return 0;
  }
  return Math.min(1, Math.max(0, value));
}
