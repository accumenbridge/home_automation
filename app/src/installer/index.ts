/**
 * Installer mode — the public surface.
 *
 * Everything except the `screens/` folder is plain TypeScript with no
 * `react-native` import, so the QR parser, the signal thresholds, the survey
 * validation, the offline outbox and the sign-off gate all run under
 * `npx jest` with no device attached. That matters more here than anywhere
 * else in the app: this is the code that decides whether a job can be handed
 * over, and it has to be provable without a house.
 */

export type {
  AcSurvey,
  BomLine,
  BoardWay,
  BusinessExtras,
  CameraSurvey,
  CivilItem,
  Contact,
  DbWay,
  DistributionBoard,
  Earthing,
  ExpectationTick,
  Finding,
  FindingSeverity,
  GateSurvey,
  GeyserSurvey,
  HandoverLanguage,
  HubSiting,
  IncomingSupply,
  Inverter,
  JobHeader,
  LoadType,
  Loads,
  NetworkSurvey,
  NvrSurvey,
  Occupancy,
  OtherLoad,
  Partition,
  Phase,
  PhaseConfig,
  PhotoRecord,
  PlateBrand,
  Product,
  PumpSurvey,
  RelayType,
  RoomSurvey,
  SignOff,
  Signature,
  SignalReading,
  SignalVerdict,
  SiteType,
  Survey,
  SwitchBoard,
  Tariff,
  UnknownNote,
  WaterStorage,
  Waveform,
} from './types';

export {
  DEVICE_TYPES,
  QR_PREFIX,
  QR_VERSION,
  QrRejected,
  URL_PREFIX,
  adviceFor,
  crc16,
  encodeDeviceQr,
  normalise,
  parseDeviceQr,
  type QrRejectReason,
  type ScannedDevice,
} from './qr';

export {
  MARGINAL_FLOOR_DBM,
  PASS_DBM,
  REQUIRED_SAMPLES,
  REQUIRED_SETTLE_SECONDS,
  addSample,
  expectedLocations,
  remedyFor,
  summarise,
  surveyStatus,
  verdictFor,
  worst,
  type SignalSummary,
  type SignalSurveyStatus,
} from './signal';

export {
  UNKNOWN,
  blankSurvey,
  completeness,
  contentHash,
  hasProduct,
  isMarkedUnknown,
  markUnknown,
  patchSection,
  progress,
  setExpectation,
  setList,
  stableStringify,
  upsertFinding,
  type ListKey,
  type SectionKey,
  type SectionProgress,
} from './survey';

export {
  EXPECTATIONS,
  applicableExpectations,
  reconcileExpectations,
  type ExpectationDefinition,
} from './expectations';

export {
  DAYLIGHT_LUX,
  MAX_NEUTRAL_EARTH_VOLTS,
  MIN_BOX_DEPTH_MM,
  TANK_MAX_CM,
  TANK_MIN_CM,
  VEYVIZ_DIN_MODULES,
  blockersFor,
  requiredDinModules,
  validate,
  type Blocker,
  type Validation,
} from './validate';

export { bomGaps, deriveBom } from './bom';

export {
  PHOTO_REQUIREMENTS,
  missingPhotos,
  pendingUploads,
  photoFilename,
  photoStatus,
  recordPhoto,
  type PhotoRequirement,
  type PhotoStatus,
} from './photos';

export {
  CHECKLIST,
  EMPTY_CHECKLIST,
  checklistFor,
  checklistProgress,
  defer,
  tick,
  untick,
  type ChecklistItem,
  type ChecklistProgress,
  type ChecklistRow,
  type ChecklistState,
  type Dependency,
  type Reachability,
} from './checklist';

export {
  JsonDocument,
  MemoryStore,
  asyncStorageAdapter,
  namespaced,
  type AsyncStorageLike,
  type KeyValueStore,
} from './storage';

export {
  OUTBOX_KEY,
  Outbox,
  describeOp,
  type OutboxOp,
  type OutboxOpKind,
  type OutboxSnapshot,
  type OutboxTarget,
  type SyncTarget,
} from './outbox';

export {
  SignOffRefused,
  editedAfterSigning,
  handoverNote,
  readiness,
  signOff,
  type SignOffBlocker,
  type SignOffInput,
  type SignOffReadiness,
} from './signoff';

export {
  DuplicateNode,
  InstallSession,
  pendingSummary,
  type ProvisionedNode,
  type SessionOptions,
  type SessionState,
} from './session';

export {
  connectivityLine,
  dependencyColour,
  dependencyLabel,
  palette,
  rssiSentence,
  verdictColour,
  verdictLabel,
} from './ui';

export { InstallerApp, type InstallerAppProps, type InstallerTab } from './screens/InstallerApp';
export { ScanScreen, type ScanScreenProps } from './screens/ScanScreen';
export { COMMON_ROOMS, RoomAssignScreen, type RoomAssignScreenProps } from './screens/RoomAssignScreen';
export { SignalTestScreen, type SignalTestScreenProps } from './screens/SignalTestScreen';
export { ChecklistScreen, type ChecklistScreenProps } from './screens/ChecklistScreen';
export { SurveyScreen, type SurveyScreenProps } from './screens/SurveyScreen';
export { PhotosScreen, type PhotosScreenProps } from './screens/PhotosScreen';
export { SignOffScreen, type SignOffScreenProps } from './screens/SignOffScreen';
export { OutboxScreen, type OutboxScreenProps } from './screens/OutboxScreen';
