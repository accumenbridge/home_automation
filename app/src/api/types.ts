/**
 * The domain types the screens code against.
 *
 * These are the app's shapes, not the hub's JSON. The wire uses snake_case and
 * flat dictionaries because Python wrote it; the readers in `client.ts` do the
 * translation once, here, so that a rename on the hub is a compile error in one
 * file rather than a `undefined` rendered as a blank tile in four screens.
 *
 * Where a field can be absent it is typed `| null`, never optional-and-missing.
 * A screen has to decide what to show for "we do not know", and a type that
 * lets it forget is a type that produces a blank.
 */

/** Alert tiers. Mirrors `AlertTier` in `hub/veyviz_agent/types.py`. */
export type AlertTier = 'safety' | 'financial' | 'informational';

/**
 * Something the hub wants a person to know.
 *
 * `rupees` rather than kWh is deliberate on the hub side and preserved here:
 * customers reason in rupees, and the translation is ours to do rather than
 * theirs.
 */
export interface Alert {
  readonly type: string;
  readonly tier: AlertTier;
  readonly message: string;
  readonly at: string | null;
  readonly site: string | null;
  readonly room: string | null;
  readonly rupees: number | null;
  readonly detail: Readonly<Record<string, unknown>>;
}

/**
 * What kind of thing an entity is, as the hub's `GET /entities` reports it.
 *
 * Kept as a plain string with the known values named: the hub adds entity kinds
 * as firmware grows, and an app that threw on an unrecognised one would break a
 * house on the day it was upgraded.
 */
export type EntityKind =
  | 'switch'
  | 'light'
  | 'sensor'
  | 'binary_sensor'
  | 'number'
  | 'text_sensor'
  | 'cover'
  | 'climate'
  | 'button'
  | (string & {});

export interface EntityDescriptor {
  /** `device.entity`, e.g. `sw_bed1.relay1`. */
  readonly key: string;
  readonly device: string;
  readonly entity: string;
  readonly kind: EntityKind;
}

/** One device's link health, from `GET /diagnostics`. */
export interface DeviceHealth {
  readonly name: string;
  readonly connected: boolean;
  readonly connects: number;
  readonly drops: number;
  readonly lastDropReason: string | null;
}

/** `GET /diagnostics`. Everything a support call needs, in one request. */
export interface Diagnostics {
  readonly site: string;
  readonly at: string | null;
  readonly devices: readonly DeviceHealth[];
  readonly entityCount: number;
  readonly modules: Readonly<Record<string, unknown>>;
  readonly storeRows: Readonly<Record<string, number>> | null;
  readonly sessions: number;
  readonly subscribers: number;
  readonly commandsServed: number;
  readonly requestsServed: number;
  readonly rejected: number;
}

/** `GET /health`. */
export interface Health {
  readonly status: 'ok' | 'degraded' | (string & {});
  readonly site: string;
  readonly at: string | null;
  readonly devicesTotal: number;
  readonly devicesConnected: number;
  readonly provisioned: boolean;
}

/** A provisioned device record. The encryption key is never in here. */
export interface ProvisionedDevice {
  readonly name: string;
  readonly host: string;
  readonly deviceType: string;
  readonly room: string | null;
  readonly encryptionKeySet: boolean;
  readonly addedAt: string | null;
}

/** `GET /provision/site`. */
export interface SiteConfig {
  readonly name: string | null;
  readonly lat: number | null;
  readonly lon: number | null;
  readonly timezone: string | null;
  readonly tariff: string | null;
  readonly billingCycle: string | null;
}

/** `GET /provision/status`. */
export interface ProvisionStatus {
  readonly provisioned: boolean;
  readonly site: string;
  readonly devices: number;
  readonly tokenSet: boolean;
  /**
   * The hub is factory-fresh and accepting provisioning writes from loopback
   * with no token. Surfaced so an installer can see the window is still open --
   * and close it -- rather than discovering months later that it never was.
   */
  readonly firstRunWindowOpen: boolean;
}

/** What a new device needs. `encryptionKey` goes in and never comes back out. */
export interface DeviceProvisionRequest {
  readonly name: string;
  readonly host: string;
  readonly deviceType?: string;
  readonly room?: string | null;
  readonly encryptionKey?: string;
}
