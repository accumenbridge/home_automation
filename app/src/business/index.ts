/**
 * Veyviz Business — the B2B shell's public surface.
 *
 * Everything below the screens is plain TypeScript with no `react-native`
 * import, which is what lets the correlation, the review workflow, the reports
 * and the exports be exercised by `npx jest` on a CI box with no emulator. The
 * `.tsx` screens are the only files that touch the framework, and they are thin
 * on purpose.
 */

export type {
  AttendanceDay,
  AttendancePunch,
  AttendanceStatus,
  BusinessSite,
  CameraHealth,
  CameraReport,
  CameraVerdict,
  FootfallBucket,
  FootfallCrossing,
  Incident,
  IncidentKind,
  IncidentStatus,
  ItemPassEvent,
  PosLineItem,
  PosTransaction,
  ReviewAction,
  ReviewEntry,
  RupeeBasis,
  Shift,
} from './types';

export {
  DEFAULT_BASKET_TAIL_MS,
  DEFAULT_MATCH_WINDOW_MS,
  DEFAULT_MIN_CONFIDENCE,
  correlate,
  fnv1a64,
  incidentId,
  pairPasses,
  priceUnscanned,
  utf8Bytes,
  type CorrelateOptions,
  type CorrelationResult,
  type SkippedTill,
} from './correlate';

export {
  MIN_DISMISSAL_NOTE,
  ReviewRejected,
  applyReview,
  availableActions,
  canApply,
  isOpen,
  ownerOf,
  timeToDecisionMs,
  type ReviewRequest,
} from './review';

export {
  buildFeed,
  cashierRanking,
  matches,
  siteExposure,
  type Feed,
  type FeedFilter,
  type FeedSort,
  type SiteExposure,
  type SiteGroup,
} from './feed';

export {
  DEFAULT_DEBOUNCE_MS,
  DEFAULT_MAX_SHIFT_MS,
  computeAttendance,
  dayStart,
  localDate,
  summariseAttendance,
  type AttendanceOptions,
  type AttendanceSummary,
} from './attendance';

export {
  HOUR_MS,
  bucketFootfall,
  conversion,
  overallConversion,
  type BucketOptions,
  type ConversionRow,
  type FootfallSeries,
  type TransactionTick,
} from './footfall';

export {
  DEFAULT_FPS_FLOOR,
  DEFAULT_INFERENCE_CEILING_MS,
  DEFAULT_OFFLINE_AFTER_MS,
  DEFAULT_STALE_AFTER_MS,
  judgeCamera,
  rollupCameras,
  sitesNotFullyCovered,
  type CameraRollup,
  type HealthOptions,
} from './cameras';

export { UTF8_BOM, csvCell, csvRow, parseCsv, toCsv, type CsvCell, type CsvTable } from './csv';

export {
  A4_HEIGHT,
  A4_WIDTH,
  PdfDocument,
  fitText,
  textWidth,
  toWinAnsi,
  toWinAnsiCounted,
  wrapText,
  type PdfFont,
  type PdfOptions,
  type TableColumn,
} from './pdf';

export {
  INCIDENT_COLUMNS,
  attendanceCsv,
  attendancePdf,
  camerasCsv,
  footfallCsv,
  formatTimestamp,
  incidentsCsv,
  incidentsCsvTable,
  incidentsPdf,
  rupeeCell,
  type ReportContext,
} from './reports';

export {
  RestBusinessApi,
  asEpochMs,
  readCamera,
  readCrossing,
  readIncident,
  readPass,
  readPunch,
  readShift,
  readSite,
  readTransaction,
  type BusinessApi,
  type ReviewPost,
  type Window,
} from './api';

export {
  BusinessStore,
  DEFAULT_RETRY_DELAYS_MS,
  type BusinessListener,
  type BusinessState,
  type BusinessStoreOptions,
} from './store';

export {
  agoLabel,
  basisLabel,
  confidenceLabel,
  countsLabel,
  incidentValueLabel,
  palette,
  statusColour,
  statusLabel,
  verdictColour,
  verdictLabel,
} from './ui';

export { BusinessApp, type BusinessAppProps, type BusinessTab } from './screens/BusinessApp';
export { IncidentFeedScreen, type IncidentFeedScreenProps } from './screens/IncidentFeedScreen';
export {
  IncidentDetailScreen,
  type IncidentDetailScreenProps,
} from './screens/IncidentDetailScreen';
export { AttendanceScreen, type AttendanceScreenProps } from './screens/AttendanceScreen';
export { FootfallScreen, type FootfallScreenProps } from './screens/FootfallScreen';
export { CameraHealthScreen, type CameraHealthScreenProps } from './screens/CameraHealthScreen';
export { ExportScreen, type ExportPayload, type ExportScreenProps } from './screens/ExportScreen';
