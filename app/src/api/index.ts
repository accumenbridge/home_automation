/**
 * The API layer's public surface. Screens import from here.
 */

export { VeyvizClient, createVeyvizClient, type VeyvizClientOptions } from './client';
export { RestClient, DEFAULT_REST_TIMEOUT_MS, assertNotControl, type RestClientOptions } from './rest';

/**
 * The wire coercions, shared by every reader in both shells.
 *
 * Exported here so a new reader reaches for the existing ones rather than
 * writing a fourth private copy -- which is how `asNullableString` came to
 * disagree with itself across three files. See `coerce.ts`.
 */
export {
  asArray,
  asBoolean,
  asEpochMs,
  asNullableNumber,
  asNullableString,
  asNumber,
  asNumberRecord,
  asOneOf,
  asRecord,
  asString,
  asTriState,
} from './coerce';
export type {
  Alert,
  AlertTier,
  DeviceHealth,
  DeviceProvisionRequest,
  Diagnostics,
  EntityDescriptor,
  EntityKind,
  Health,
  ProvisionStatus,
  ProvisionedDevice,
  SiteConfig,
} from './types';
