/**
 * The Business shell's vocabulary.
 *
 * Veyviz Business is sold to a shop owner who runs more than one shop. What
 * they buy is not "video analytics"; it is an answer to "how much did the tills
 * cost me last week, and which branch". Every type here exists to keep that
 * question answerable and, more importantly, to keep it *honestly* answerable.
 *
 * Two rules carry over from `docs/architecture.md` and they shape most of these
 * shapes:
 *
 * * **Rule 3 — an unknown is not a zero.** `rupees` is `number | null`, never a
 *   defaulted `0`. A non-scan we could not price is not a ₹0 loss, and a feed
 *   that renders it as one teaches the owner that the product under-reports.
 *   Everything that can be unmeasurable says so in its type.
 * * **Money is derived, and the derivation is recorded.** `RupeeBasis` travels
 *   with every priced incident, because the first question a shop owner asks
 *   about a ₹1,240 figure is where it came from, and "the algorithm" is the
 *   answer that loses the account.
 */

/** A shop. Sites are the top-level grouping in every Business screen. */
export interface BusinessSite {
  readonly id: string;
  readonly name: string;
  /** Town, for the feed header. Two branches called "Main" is normal. */
  readonly city: string | null;
  /** IANA zone. Shops in one chain can straddle zones; reports must not. */
  readonly timezone: string;
  readonly tills: readonly string[];
  readonly cameras: readonly string[];
  /**
   * Median rupee value of one item in this shop's baskets, from the POS feed.
   * `null` until enough baskets have been seen. It is the last-resort pricing
   * basis and it is deliberately allowed to be absent.
   */
  readonly medianItemRupees: number | null;
}

/** What the vision box thinks it saw. Strings, because the list grows. */
export type IncidentKind =
  /** An item crossed the scan line and no POS line item followed. */
  | 'non_scan'
  /** A scan happened with nothing crossing the belt: a fake beep. */
  | 'phantom_scan'
  /** The drawer opened with no sale within the window. */
  | 'till_open_no_sale'
  /** A refund was rung with no customer at the counter. */
  | 'refund_no_customer'
  /** Motion inside the shop outside its declared opening hours. */
  | 'after_hours_motion'
  | (string & {});

/**
 * Where an incident is in the review workflow.
 *
 * `new` is not "unread": it means nobody has taken responsibility for it. The
 * distinction matters because the feed's promise to a multi-site owner is that
 * a manager somewhere is looking at each one.
 */
export type IncidentStatus = 'new' | 'in_review' | 'confirmed' | 'dismissed' | 'escalated';

/** How a rupee figure was arrived at. Shown next to the figure, always. */
export type RupeeBasis =
  /** Priced from the POS lines in the same basket. The good case. */
  | 'basket_mean'
  /** The basket had no priced lines; the shop's median item value was used. */
  | 'site_median'
  /** The POS gave us the exact line that was later voided. Exact, not derived. */
  | 'pos_exact'
  /** Nothing to price from. `rupees` is null and the screen says so. */
  | 'unpriced';

/** One POS line item, as the till exported it. */
export interface PosLineItem {
  readonly sku: string;
  readonly description: string;
  readonly quantity: number;
  /** Rupees for the whole line, not per unit. */
  readonly rupees: number;
  /** Epoch ms the item was scanned. */
  readonly at: number;
  readonly voided: boolean;
}

/** One basket. The unit the correlator matches vision against. */
export interface PosTransaction {
  readonly id: string;
  readonly siteId: string;
  readonly tillId: string;
  readonly cashierId: string | null;
  readonly cashierName: string | null;
  /** Epoch ms the basket opened and closed. */
  readonly openedAt: number;
  readonly closedAt: number;
  readonly lines: readonly PosLineItem[];
  readonly totalRupees: number;
}

/**
 * One item observed crossing the scan line, from the edge-vision box.
 *
 * Mirrors what `edge-vision/pipeline/events.py` emits for a `line_crossed`
 * rule: a track id, a camera, a time, and no pixels. The clip stays on the box.
 */
export interface ItemPassEvent {
  readonly id: string;
  readonly siteId: string;
  readonly tillId: string;
  readonly cameraId: string;
  readonly trackId: number;
  /** Epoch ms the foot point crossed the line. */
  readonly at: number;
  /** Detector confidence, 0..1. */
  readonly confidence: number;
  /** Clip identifier on the local box. Never a URL to the cloud. */
  readonly clipId: string | null;
}

/** A review action written by a person, kept forever. */
export interface ReviewEntry {
  readonly at: number;
  readonly actor: string;
  readonly action: ReviewAction;
  readonly note: string | null;
  readonly fromStatus: IncidentStatus;
  readonly toStatus: IncidentStatus;
}

export type ReviewAction = 'claim' | 'confirm' | 'dismiss' | 'escalate' | 'reopen';

/** One thing worth a manager's minute. */
export interface Incident {
  readonly id: string;
  readonly siteId: string;
  readonly siteName: string;
  readonly kind: IncidentKind;
  /** Epoch ms. */
  readonly at: number;
  readonly tillId: string;
  readonly cameraId: string | null;
  readonly clipId: string | null;
  /** Items the camera saw cross the belt. */
  readonly itemsSeen: number;
  /** Priced lines the till rang for the same basket. */
  readonly itemsScanned: number;
  /** `itemsSeen - itemsScanned`, floored at zero, kept explicit for the UI. */
  readonly unscannedCount: number;
  /** Rupees at risk. `null` when nothing could price it. Never `0` for unknown. */
  readonly rupees: number | null;
  readonly rupeeBasis: RupeeBasis;
  /** Lowest detector confidence among the contributing passes, 0..1. */
  readonly confidence: number;
  readonly posTransactionId: string | null;
  readonly cashierId: string | null;
  readonly cashierName: string | null;
  readonly status: IncidentStatus;
  /**
   * Rupees as they stood when a person confirmed. Locked, because a later POS
   * correction must not silently re-price a loss somebody already signed off.
   */
  readonly confirmedRupees: number | null;
  readonly review: readonly ReviewEntry[];
}

// ------------------------------------------------------------------ people

/** A staff clock event, from a badge reader or a staff-door line crossing. */
export interface AttendancePunch {
  readonly staffId: string;
  readonly staffName: string;
  readonly siteId: string;
  readonly at: number;
  readonly direction: 'in' | 'out';
  readonly source: 'badge' | 'vision' | 'manual';
}

/** A rostered shift, in site-local minutes past midnight. */
export interface Shift {
  readonly staffId: string;
  readonly siteId: string;
  /** Local date, `YYYY-MM-DD`. */
  readonly date: string;
  readonly startMinute: number;
  readonly endMinute: number;
  /** Minutes of lateness tolerated before it is reported as late. */
  readonly graceMinutes: number;
}

export type AttendanceStatus = 'present' | 'late' | 'absent' | 'incomplete';

export interface AttendanceDay {
  readonly staffId: string;
  readonly staffName: string;
  readonly siteId: string;
  readonly date: string;
  readonly firstIn: number | null;
  readonly lastOut: number | null;
  /** Worked hours, or `null` when a punch is missing. Never estimated. */
  readonly hours: number | null;
  readonly lateMinutes: number | null;
  readonly status: AttendanceStatus;
  /** Why the row looks the way it does, in one clause, for the CSV. */
  readonly note: string | null;
}

// --------------------------------------------------------------- footfall

/** A person crossing a counted line, from the entrance camera. */
export interface FootfallCrossing {
  readonly siteId: string;
  readonly at: number;
  readonly direction: 'in' | 'out';
}

export interface FootfallBucket {
  readonly siteId: string;
  /** Epoch ms of the bucket's start. */
  readonly startedAt: number;
  readonly durationMs: number;
  readonly entered: number;
  readonly exited: number;
  /** Running occupancy at the end of the bucket, floored at zero. */
  readonly occupancy: number;
}

// ----------------------------------------------------------------- cameras

export type CameraVerdict = 'ok' | 'degraded' | 'blind' | 'offline' | 'unknown';

/** What the vision box last said about one stream. */
export interface CameraReport {
  readonly cameraId: string;
  readonly siteId: string;
  readonly name: string;
  /** Epoch ms of the last decoded frame, or `null` if it never produced one. */
  readonly lastFrameAt: number | null;
  /** Frames per second over the last minute, or `null` when not measured. */
  readonly fps: number | null;
  /** Frames per second the rule set needs to work. */
  readonly requiredFps: number;
  readonly rtspReachable: boolean | null;
  /** Detector inference latency in ms, or `null`. */
  readonly inferenceMs: number | null;
}

export interface CameraHealth extends CameraReport {
  readonly verdict: CameraVerdict;
  /** Plain words. This is what a shop owner forwards to their CCTV installer. */
  readonly reason: string;
  /** Age of the last frame in ms, or `null` when there has never been one. */
  readonly ageMs: number | null;
}
