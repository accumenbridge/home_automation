/**
 * The connection layer's public surface.
 *
 * Screens import from here and from `src/api`. Nothing outside this folder
 * should reach into `socket.ts` or `commandGate.ts` directly -- not because the
 * files are secret, but because the no-queue rule is enforced at exactly one
 * door ({@link ConnectionManager.command}) and a screen that opened a socket of
 * its own would be a second door.
 */

export { VirtualClock, flushMicrotasks, systemClock } from './clock';
export type { Clock, TimerHandle } from './clock';

export {
  CommandGate,
  DEFAULT_COMMAND_TIMEOUT_MS,
  type CommandGateOptions,
  type CommandResult,
  type DiscardReason,
  type DiscardRecord,
  type GateLink,
} from './commandGate';

export {
  DEFAULT_HUB_PORT,
  DEFAULT_PROBE_TIMEOUT_MS,
  discoverLocalHub,
  hubCandidates,
  localEndpoint,
  localHttpUrl,
  localWsUrl,
  probeHub,
  type DiscoveryOptions,
  type HealthReport,
  type HubCandidate,
  type ProbeResult,
} from './discovery';

export {
  BadCommandError,
  CommandTimeoutError,
  ConnectionError,
  ControlPathViolationError,
  ControlUnavailableError,
  HttpError,
  HubRejectedError,
  LinkLostError,
  hubError,
  type ErrorCode,
} from './errors';

export { RequestTimeout, requestJson, type JsonRequest, type JsonResult } from './http';

export {
  ConnectionManager,
  DEFAULT_BACKOFF_MS,
  DEFAULT_LOCAL_RECHECK_MS,
  remoteEndpointFor,
  type ConnectionManagerOptions,
  type LocalConfig,
  type RemoteConfig,
} from './manager';

export { platformFetch, platformWebSocketFactory } from './platform';

export {
  API_ROOT,
  decodeServerMessage,
  encodeClientMessage,
  isEntityKey,
  readEntityState,
  readStatesMap,
  splitEntityKey,
  type ClientMessage,
  type ClientOp,
  type ServerMessage,
} from './protocol';

export {
  DEFAULT_CONNECT_TIMEOUT_MS,
  DEFAULT_HEARTBEAT_INTERVAL_MS,
  DEFAULT_HEARTBEAT_TIMEOUT_MS,
  DEFAULT_REQUEST_TIMEOUT_MS,
  HubSocket,
  type HubSocketOptions,
} from './socket';

export { StateStore } from './stateStore';

export {
  LOCAL_LATENCY_BUDGET_MS,
  WS_CLOSED,
  WS_CLOSING,
  WS_CONNECTING,
  WS_OPEN,
  type CachedEntityState,
  type ConnectionPath,
  type ConnectionReason,
  type ConnectionState,
  type ConnectionStatus,
  type Endpoint,
  type EntityState,
  type FetchLike,
  type FetchRequestInit,
  type FetchResponseLike,
  type HubNotification,
  type NetworkInfo,
  type NetworkMonitor,
  type NotificationListener,
  type StatesListener,
  type StatusListener,
  type Unsubscribe,
  type WebSocketFactory,
  type WebSocketLike,
} from './types';
