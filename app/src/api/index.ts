/**
 * The API layer's public surface. Screens import from here.
 */

export { VeyvizClient, createVeyvizClient, type VeyvizClientOptions } from './client';
export { RestClient, DEFAULT_REST_TIMEOUT_MS, assertNotControl, type RestClientOptions } from './rest';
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
