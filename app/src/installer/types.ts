/**
 * The installer's vocabulary — and it is the survey sheet's, not a new one.
 *
 * `docs/install-survey.md` already exists as a paper document that surveyors
 * fill in at a customer's house. This file is that document's *fields*, section
 * by section, in the same order and with the same names. It is deliberately not
 * a tidier set: the paper sheet is what the office prices a job from, and a
 * digital form that quietly drops "does the changeover switch neutral as well
 * as live" is a form that produces a wrongly wired grid-voltage sense on some
 * Tuesday in Kollam.
 *
 * THREE CONVENTIONS RUN THROUGH ALL OF IT
 * ---------------------------------------
 * 1. **Nothing is optional-and-missing.** Every field is `T | null`, because
 *    the sheet's own instruction is that a blank reads as "no" to whoever
 *    prices the job. `null` means "not answered yet" and the completeness check
 *    can see it.
 * 2. **`UNKNOWN` is a first-class answer, and it carries a reason.** The paper
 *    sheet says: write UNKNOWN and why, never leave it blank. So
 *    {@link UnknownNote} exists and {@link Survey.unknowns} holds them. A
 *    survey with unknowns can still be submitted; a survey with silent blanks
 *    cannot.
 * 3. **A measurement that fails a stated threshold becomes a finding
 *    automatically.** N–E above 5 V, a box shallower than 25 mm, a tank offset
 *    under 20 cm: the sheet calls each of these a finding rather than a note,
 *    and `validate.ts` raises them without the surveyor having to remember.
 */

// ------------------------------------------------------------- §0 job header

export type SiteType =
  | 'independent_house'
  | 'villa_gated'
  | 'apartment'
  | 'shop'
  | 'office'
  | 'restaurant'
  | 'society_gate'
  | 'farm';

export type Occupancy = 'full_time' | 'weekends' | 'vacant_caretaker' | 'tenanted';

export type Product = 'assure' | 'living' | 'vitals' | 'guardian' | 'gate' | 'farm' | 'business';

export type HandoverLanguage = 'ml' | 'en' | 'hi' | 'ta';

export interface Contact {
  readonly name: string;
  readonly phone: string;
}

export interface JobHeader {
  /** `YYYY-MM-DD`, entered by the surveyor. Not read from the device clock. */
  readonly surveyDate: string | null;
  readonly surveyorName: string | null;
  readonly surveyorId: string | null;
  readonly customerName: string | null;
  readonly siteAddress: string | null;
  readonly district: string | null;
  readonly siteContact: Contact | null;
  readonly decisionMaker: Contact | null;
  /** NRI owner: the reason handover has to work in another time zone. */
  readonly ownerAbroad: boolean | null;
  readonly ownerCountry: string | null;
  readonly ownerUtcOffsetMinutes: number | null;
  readonly keyholder: Contact | null;
  readonly keyholderVisitFrequency: string | null;
  readonly language: HandoverLanguage | null;
  readonly siteType: SiteType | null;
  readonly occupancy: Occupancy | null;
  readonly products: readonly Product[];
  /** In the customer's own words. Quoted back at handover. */
  readonly statedProblem: string | null;
  readonly buildingAgeYears: number | null;
  readonly lastRewiringYear: number | null;
  readonly underConstruction: boolean | null;
}

// -------------------------------------------------------- §1 incoming supply

export type Tariff = 'lt1a_domestic' | 'lt7_commercial' | 'lt4_industrial' | 'other';
export type PhaseConfig = 'single' | 'three';
export type MeterType = 'electromechanical' | 'static' | 'smart_prepaid';
export type OutagePattern = 'rare' | 'daily_short' | 'long_monsoon' | 'scheduled';
export type Phase = 'R' | 'Y' | 'B';

export interface IncomingSupply {
  readonly ksebConsumerNumber: string | null;
  readonly tariff: Tariff | null;
  readonly phaseConfig: PhaseConfig | null;
  readonly connectedLoadKw: number | null;
  readonly meterType: MeterType | null;
  readonly mainSwitchAmps: number | null;
  readonly incomingCableMm2: number | null;
  readonly measuredLineNeutralVolts: number | null;
  /** `HH:MM`, because a 250 V reading at 03:00 means something different. */
  readonly measuredAtLocalTime: string | null;
  /** Above 5 V is a Safety finding, raised automatically. */
  readonly measuredNeutralEarthVolts: number | null;
  readonly outagePattern: OutagePattern | null;
  readonly scheduledCutTime: string | null;
  readonly solarKw: number | null;
  readonly solarType: 'on_grid' | 'off_grid' | 'hybrid' | null;
  readonly netMetering: boolean | null;
  /** Only meaningful on three-phase: which phase each automated circuit is on. */
  readonly circuitPhases: readonly { circuit: string; phase: Phase }[];
}

// ----------------------------------------------------- §2 distribution board

export interface DbWay {
  readonly way: number;
  readonly ratingAmps: number | null;
  readonly curve: 'B' | 'C' | null;
  readonly rcbo: boolean | null;
  readonly cableMm2: number | null;
  readonly labelledAs: string | null;
  /** What actually went off when the MCB was switched. Builder labels lie. */
  readonly verifiedAs: string | null;
  readonly automate: boolean;
}

export interface DistributionBoard {
  readonly location: string | null;
  readonly makeModel: string | null;
  /** Metal means the node needs an external antenna. Drives the BOM. */
  readonly enclosure: 'abs' | 'metal' | null;
  readonly mounting: 'surface' | 'flush' | 'outdoor_ip' | null;
  readonly ipRating: string | null;
  readonly totalWays: number | null;
  readonly freeModules: number | null;
  readonly hasSubBoard: boolean | null;
  readonly subBoardLocation: string | null;
  readonly rccbPresent: boolean | null;
  readonly rccbAmps: number | null;
  readonly rccbMilliamps: number | null;
  /** `false` here is a Safety finding, not a note. */
  readonly rccbTripsOnTest: boolean | null;
  readonly rccbTestRefused: boolean;
  readonly separateEarthBar: boolean | null;
  readonly spareNeutralTerminals: number | null;
  readonly busbar: 'comb' | 'loop' | null;
  readonly coverAccess: 'easy' | 'painted_shut' | 'sealed' | null;
  readonly antennaGlandSpace: boolean | null;
  readonly ways: readonly DbWay[];
  /** Circuits to be switched, each of which costs 2 DIN modules of contactor. */
  readonly switchedCircuits: number | null;
}

// ------------------------------------------------------------- §3 earthing

export interface Earthing {
  readonly pitAccessible: boolean | null;
  readonly pitCount: number | null;
  readonly conductorDescription: string | null;
  readonly neutralEarthVolts: number | null;
  readonly socketTester: 'correct' | 'no_earth' | 'reversed' | 'other' | null;
  readonly earthResistanceOhms: number | null;
  readonly gateHasOwnRod: boolean | null;
}

// -------------------------------------------------------------- §4 inverter

/**
 * The waveform question, which decides what can be sold.
 *
 * `unknown` is a real value and the sheet is explicit about what to do with it:
 * assume modified sine, quote on that basis, and photograph the nameplate.
 */
export type Waveform = 'pure_sine' | 'modified_sine' | 'unknown';

export interface Inverter {
  readonly present: boolean | null;
  readonly makeModel: string | null;
  readonly ratingVa: number | null;
  readonly waveform: Waveform | null;
  readonly waveformDeterminedBy:
    | 'nameplate'
    | 'model_number'
    | 'manual'
    | 'customer'
    | 'dealer'
    | 'scope'
    | null;
  readonly batteryType: 'tubular' | 'flat_plate' | 'li_ion' | null;
  readonly batteryAh: number | null;
  readonly batteryCount: number | null;
  readonly batteryAgeYears: number | null;
  readonly reportedBackupHours: number | null;
  readonly changeover: 'built_in' | 'external_ats' | 'contactor' | 'manual' | null;
  /**
   * Double-pole means the grid-side sense needs its own grid neutral run.
   * Getting this wrong produces a plausible, stable, fictitious grid voltage
   * during every outage. See `wiring-and-pinmap.md` §4.6.
   */
  readonly changeoverSwitchesNeutral: 'single_pole' | 'double_pole' | null;
  readonly backedCircuits: string | null;
  readonly spareWayOnBackedRail: boolean | null;
  readonly heavyLoadOnBackedRail: string | null;
}

// ----------------------------------------------------------------- §5 loads

export interface GeyserSurvey {
  readonly present: boolean | null;
  readonly count: number | null;
  readonly locations: string | null;
  readonly ratingKw: number | null;
  readonly tankLitres: number | null;
  readonly type: 'storage' | 'instant' | 'solar_backup' | null;
  readonly dedicatedMcbWay: number | null;
  readonly isolatorAtBathroom: boolean | null;
  readonly currentControl: 'wall_switch' | 'timer' | 'none' | null;
  readonly morningBathTime: string | null;
  readonly eveningBathTime: string | null;
  readonly complaint: string | null;
}

export interface PumpSurvey {
  readonly present: boolean | null;
  readonly location: 'sump' | 'well' | 'borewell' | 'terrace' | null;
  readonly ratingHp: number | null;
  readonly phase: PhaseConfig | null;
  readonly starter: 'dol' | 'capacitor' | 'star_delta' | 'submersible_panel' | null;
  readonly starterLocation: string | null;
  readonly existingController: 'none' | 'mechanical_float' | 'electronic' | null;
  /** Removing a customer's auto-starter needs their initials on the sheet. */
  readonly existingControllerDecision: 'left_in_series' | 'removed' | null;
  readonly customerInitials: string | null;
  readonly dedicatedMcbWay: number | null;
  readonly runsDryToday: boolean | null;
  readonly complaint: string | null;
}

export interface AcSurvey {
  readonly index: number;
  readonly room: string | null;
  readonly make: string | null;
  readonly model: string | null;
  readonly tonnage: number | null;
  readonly inverterAc: boolean | null;
  readonly remoteModel: string | null;
  readonly protocol: string | null;
  readonly dedicatedMcbWay: number | null;
  readonly lineOfSight: 'direct' | 'bounced' | 'blocked' | null;
  readonly distanceM: number | null;
  readonly obstructions: string | null;
  readonly worksFromNodePosition: boolean | null;
  /**
   * Whether the AC's circuit is metered.
   *
   * IR is one-way; a lost command is detected by watching power draw. With no
   * metering there is no detection, and this customer's "AC not responding"
   * complaints are undiagnosable. Recorded so the quote can say so.
   */
  readonly circuitMetered: boolean | null;
}

export interface OtherLoad {
  readonly load: string;
  readonly room: string | null;
  readonly watts: number | null;
  readonly circuit: string | null;
  readonly automate: boolean;
  readonly notes: string | null;
}

export interface Loads {
  readonly geyser: GeyserSurvey;
  readonly pump: PumpSurvey;
  readonly acs: readonly AcSurvey[];
  readonly other: readonly OtherLoad[];
}

// --------------------------------------------------------- §6 water storage

export interface WaterStorage {
  readonly overheadLitres: number | null;
  readonly tankMaterial: 'plastic' | 'concrete' | 'steel' | null;
  readonly tankInternalHeightCm: number | null;
  /** Must be ≥ 20 cm — the JSN-SR04T's near limit. Below it is a blocker. */
  readonly sensorToMaxWaterCm: number | null;
  /** Must be ≤ 400 cm — its far limit. */
  readonly sensorToBottomCm: number | null;
  readonly lidOpenableWithFlatMount: boolean | null;
  readonly inletPosition: string | null;
  readonly ladderAccess: boolean | null;
  readonly cableRouteM: number | null;
  readonly existingFloatSwitch: 'none' | 'working' | 'not_working' | null;
  readonly source: 'sump' | 'open_well' | 'borewell' | 'kwa' | null;
  readonly sumpLitres: number | null;
  readonly kwaSchedule: string | null;
  readonly observedFillMinutes: number | null;
  readonly dailyConsumptionLitres: number | null;
  readonly sourceRunsDry: boolean | null;
}

// ------------------------------------------------------- §7 wifi and network

export interface NetworkSurvey {
  readonly isp: string | null;
  readonly planDownMbps: number | null;
  readonly planUpMbps: number | null;
  readonly measuredUpMbps: number | null;
  readonly routerMakeModel: string | null;
  readonly routerLocation: string | null;
  readonly band24: boolean | null;
  readonly band5: boolean | null;
  readonly separate24Ssid: boolean | null;
  readonly channel24: number | null;
  readonly congestion: 'low' | 'medium' | 'high' | null;
  readonly meshNodes: number | null;
  readonly routerAdminAccess: boolean | null;
  readonly staticIpPossible: 'yes' | 'no' | 'cgnat' | null;
  readonly customerWillAddIotSsid: boolean | null;
  /**
   * The single most consequential box in §7.
   *
   * A router that dies in every outage takes remote visibility with it, and
   * every outage becomes a "the system is down" call.
   */
  readonly routerOnInverterRail: boolean | null;
  readonly routerHasOwnUps: boolean | null;
}

export type SignalVerdict = 'pass' | 'marginal' | 'fail';

/** One row of §7.1. Three readings, worst taken, and a cover reading. */
export interface SignalReading {
  readonly id: string;
  /** Where the node will actually be, not the middle of the room. */
  readonly location: string;
  readonly proposedDevice: string | null;
  /** Every dBm sample taken, in order. At least three, per the sheet. */
  readonly openSamples: readonly number[];
  /** Samples with the DB cover on or the plate back. Metal costs 15–25 dB. */
  readonly coveredSamples: readonly number[];
  /** Seconds the phone was held still before the first sample was kept. */
  readonly settleSeconds: number;
  readonly remedyQuoted: string | null;
  /** Epoch ms. Injected. */
  readonly at: number;
}

// ---------------------------------------------------- §8 wall switch boards

export type PlateBrand =
  | 'anchor_roma'
  | 'legrand_myrius'
  | 'havells_crabtree'
  | 'gm'
  | 'schneider_livia'
  | 'panasonic'
  | 'other';

export type LoadType = 'light' | 'fan' | 'socket' | 'geyser' | 'motor' | 'other';
export type RelayType = 'latching' | 'fail_open';

export interface BoardWay {
  readonly way: number;
  readonly description: string | null;
  readonly roomServed: string | null;
  readonly loadType: LoadType | null;
  readonly watts: number | null;
  readonly veyvizChannel: number | null;
  readonly relayType: RelayType | null;
  /**
   * A general-purpose socket that could one day take an iron or an immersion
   * rod. Firmware cannot know this; the surveyor is the enforcement, and the
   * sheet says so.
   */
  readonly couldTakeAHeater: boolean | null;
}

export interface SwitchBoard {
  readonly id: string;
  readonly room: string | null;
  readonly brand: PlateBrand | null;
  readonly size: '2M' | '3M' | '4M' | '6M' | '8M' | '12M' | null;
  readonly boxType: 'metal' | 'pvc' | null;
  /** Measured with the plate off. Below 25 mm the module does not fit. */
  readonly clearDepthMm: number | null;
  readonly neutralPresent: boolean | null;
  readonly earthPresent: boolean | null;
  readonly wayCount: number | null;
  readonly waysToAutomate: number | null;
  readonly twoWaySwitching: string | null;
  readonly fanRegulator: 'none' | 'electronic' | 'step_resistive' | 'rotary' | null;
  /** `true` is a Safety finding: a switched neutral must be corrected. */
  readonly switchesNeutral: boolean | null;
  readonly wiringCondition: 'good' | 'brittle' | 'overcrowded' | null;
  readonly ways: readonly BoardWay[];
  /** If neutral has to be pulled in, it is priced here. */
  readonly neutralRunConduitM: number | null;
  readonly neutralRunCableM: number | null;
  readonly chasingNeeded: boolean | null;
  readonly makingGoodNeeded: boolean | null;
}

// ------------------------------------------------ §9 rooms and presence nodes

export type Partition = 'solid' | 'thin' | 'open';

export interface RoomSurvey {
  readonly id: string;
  readonly room: string;
  readonly lengthM: number | null;
  readonly widthM: number | null;
  readonly ceilingHeightM: number | null;
  readonly mount: 'wall' | 'ceiling' | null;
  readonly mountHeightM: number | null;
  readonly boresightPointsAt: string | null;
  readonly distanceToFarWallM: number | null;
  readonly farWallConstruction: string | null;
  readonly farWallPartition: Partition | null;
  readonly whatIsBeyond: string | null;
  /** A person behind a THIN wall is the callback this question prevents. */
  readonly personBeyond: boolean | null;
  readonly mitigation: 'range_limited' | 'reaimed' | 'customer_accepts_tuning' | null;
  readonly fanInBeam: boolean | null;
  readonly acDischargeInBeam: boolean | null;
  readonly curtainsInDraught: boolean | null;
  readonly waterFeature: boolean | null;
  readonly pets: string | null;
  readonly reflectiveWardrobe: boolean | null;
  readonly windowDirection: string | null;
  /** The daylight-suppression rule uses 300 lx. Below it in daylight is a note. */
  readonly daytimeLuxAtNode: number | null;
  readonly curtainsUsually: 'open' | 'closed' | null;
}

// ----------------------------------------------------------- §10 hub siting

export interface HubSiting {
  readonly location: string | null;
  readonly socketWithin1m5: boolean | null;
  readonly socketOnInverterRail: boolean | null;
  readonly ethernetPossible: boolean | null;
  readonly ethernetRunM: number | null;
  readonly rssiDbm: number | null;
  readonly ventilated: boolean | null;
  readonly ambientConcern: string | null;
  readonly physicallySecure: boolean | null;
  readonly furthestNodeM: number | null;
  readonly furthestNodeWalls: number | null;
}

// ------------------------------------------------------------- §11 gate

export interface GateSurvey {
  readonly gateType: 'swing' | 'sliding' | 'boom' | 'boom_and_swing' | null;
  readonly operatorMakeModel: string | null;
  readonly existingController: boolean | null;
  /** No dry contacts is the whole feasibility question for a Gate install. */
  readonly dryContactInputs: boolean | null;
  readonly limitSwitchesAccessible: boolean | null;
  readonly photocellPresent: boolean | null;
  readonly photocellWiredNc: boolean | null;
  readonly loopDetector: string | null;
  readonly mainsAtPillar: boolean | null;
  readonly pillarOnInverterRail: boolean | null;
  readonly earthRodAtPillar: boolean | null;
  readonly pillarRssiDbm: number | null;
  readonly residentsToEnrol: number | null;
  readonly existingTags: string | null;
  readonly peakVehiclesPerHour: number | null;
  readonly visitorHandling: string | null;
  readonly anprDistanceM: number | null;
  readonly anprAngleDegrees: number | null;
  readonly nightLighting: 'adequate' | 'needs_ir' | 'needs_lamp' | null;
  readonly vehicleStops: boolean | null;
}

// ----------------------------------------------- §12 cameras and NVR (Business)

export interface CameraSurvey {
  readonly index: number;
  readonly location: string | null;
  readonly makeModel: string | null;
  readonly resolution: string | null;
  readonly power: 'poe' | 'dc' | null;
  /** Without RTSP and credentials, edge vision cannot be quoted at all. */
  readonly rtspReachable: boolean | null;
  readonly credentialsAvailable: boolean | null;
  readonly onvif: boolean | null;
  readonly notes: string | null;
}

export interface NvrSurvey {
  readonly makeModel: string | null;
  readonly channelsTotal: number | null;
  readonly channelsUsed: number | null;
  readonly storageTb: number | null;
  readonly retentionDays: number | null;
  readonly sameLanAsHub: 'yes' | 'no' | 'separate_vlan' | null;
  readonly freeSwitchPorts: number | null;
  readonly onUps: boolean | null;
  readonly cctvInstaller: Contact | null;
  readonly customerAuthorisesStreamAccess: boolean | null;
}

// -------------------------------------------------- §13 Business / Farm extras

export interface BusinessExtras {
  readonly operatingHours: string | null;
  readonly staffWithAppAccess: number | null;
  readonly coldStorageUnits: number | null;
  readonly coldStorageAlarmCelsius: number | null;
  readonly signageToSchedule: string | null;
  readonly irrigationValves: string | null;
  readonly furthestValveM: number | null;
  readonly fieldPower: 'mains' | 'solar' | null;
}

// ------------------------------------------------------- §14 civil and access

export interface CivilItem {
  readonly item: string;
  readonly needed: boolean;
  readonly quantity: string | null;
  readonly note: string | null;
}

// ------------------------------------------------------------- §15 photographs

export interface PhotoRecord {
  /** The sheet's photograph number, 1..24. */
  readonly number: number;
  readonly shortName: string;
  /** `<job-id>_<number>_<short-name>.jpg`, as the sheet mandates. */
  readonly filename: string;
  /** Local file URI on the phone. Nothing is uploaded until there is a link. */
  readonly localUri: string;
  readonly takenAt: number;
  readonly caption: string | null;
  /** Which finding this photograph evidences, when it evidences one. */
  readonly findingId: string | null;
  readonly uploaded: boolean;
}

// -------------------------------------------------------- §16 findings and risks

export type FindingSeverity = 'safety' | 'blocks_install' | 'degrades_feature';

export interface Finding {
  readonly id: string;
  readonly severity: FindingSeverity;
  readonly text: string;
  readonly photoNumbers: readonly number[];
  /** The sheet's own column: was the customer told, out loud, before leaving. */
  readonly customerTold: boolean;
  readonly action: string | null;
  /** `true` when `validate.ts` raised it from a measurement, not a human. */
  readonly automatic: boolean;
}

// ------------------------------------------------------------------ §17 BOM

export interface BomLine {
  readonly device: string;
  readonly quantity: number;
  readonly where: string;
  /** Why this line exists, traced to the field that produced it. */
  readonly because: string;
}

// ------------------------------------------------------- §18 expectations set

export interface ExpectationTick {
  readonly id: string;
  readonly text: string;
  readonly said: boolean;
  /** When false, the line does not apply to this site and is not required. */
  readonly applicable: boolean;
}

// ------------------------------------------------------------- §19 sign-off

/** A captured signature: normalised stroke points, not an image. */
export interface Signature {
  readonly name: string;
  /** Strokes of `[x, y]` in 0..1 of the capture box. */
  readonly strokes: readonly (readonly (readonly [number, number])[])[];
  readonly at: number;
}

export interface SignOff {
  readonly surveyor: Signature;
  readonly customer: Signature;
  readonly quoteReference: string | null;
  readonly targetInstallDate: string | null;
  /**
   * Hash of the survey content at the moment of signing.
   *
   * Not a security primitive. It exists so that a survey edited after the
   * customer signed can be *detected* — the office compares this against a
   * rehash and sees that the document moved.
   */
  readonly contentHash: string;
  readonly at: number;
}

// -------------------------------------------------------------- the document

export interface UnknownNote {
  /** Dotted path of the field, e.g. `inverter.waveform`. */
  readonly field: string;
  /** Why it could not be answered. The sheet forbids a bare blank. */
  readonly why: string;
  readonly at: number;
}

export interface Survey {
  /** Job id. Every photograph filename starts with it. */
  readonly jobId: string;
  /** Bumped on every save. The outbox uses it for last-writer detection. */
  readonly revision: number;
  readonly header: JobHeader;
  readonly supply: IncomingSupply;
  readonly db: DistributionBoard;
  readonly earthing: Earthing;
  readonly inverter: Inverter;
  readonly loads: Loads;
  readonly water: WaterStorage;
  readonly network: NetworkSurvey;
  readonly signal: readonly SignalReading[];
  readonly boards: readonly SwitchBoard[];
  readonly rooms: readonly RoomSurvey[];
  readonly hub: HubSiting;
  readonly gate: GateSurvey | null;
  readonly cameras: readonly CameraSurvey[];
  readonly nvr: NvrSurvey | null;
  readonly businessExtras: BusinessExtras | null;
  readonly civil: readonly CivilItem[];
  readonly photos: readonly PhotoRecord[];
  readonly findings: readonly Finding[];
  readonly expectations: readonly ExpectationTick[];
  readonly signOff: SignOff | null;
  readonly unknowns: readonly UnknownNote[];
  readonly updatedAt: number;
}
