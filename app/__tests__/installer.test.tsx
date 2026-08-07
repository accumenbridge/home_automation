/**
 * Installer mode — the parts that decide whether a job can be handed over.
 *
 * The brief for this shell is one sentence long: **it has to work on a phone,
 * in a house, with no internet.** Provisioning happens before the site has
 * working WiFi; that is the whole point of doing it from a phone rather than a
 * laptop. So the tests below are mostly about what happens when nothing is
 * reachable — a scan with no network, a signal survey with no hub, a customer
 * signature with no cloud — and about the thresholds in
 * `docs/install-survey.md` that turn a measurement into a finding.
 *
 * Nothing here imports `react-native`. The QR parser, the signal maths, the
 * survey validation, the outbox and the sign-off gate all run headless.
 */

import {
  QrRejected,
  adviceFor,
  crc16,
  encodeDeviceQr,
  normalise,
  parseDeviceQr,
} from '../src/installer/qr';
import {
  MARGINAL_FLOOR_DBM,
  PASS_DBM,
  addSample,
  expectedLocations,
  summarise,
  surveyStatus,
  verdictFor,
  worst,
} from '../src/installer/signal';
import {
  blankSurvey,
  completeness,
  contentHash,
  isMarkedUnknown,
  markUnknown,
  patchSection,
  progress,
  setExpectation,
  setList,
  upsertFinding,
} from '../src/installer/survey';
import { applicableExpectations, reconcileExpectations } from '../src/installer/expectations';
import {
  MAX_NEUTRAL_EARTH_VOLTS,
  MIN_BOX_DEPTH_MM,
  TANK_MAX_CM,
  TANK_MIN_CM,
  blockersFor,
  requiredDinModules,
  validate,
} from '../src/installer/validate';
import { bomGaps, deriveBom } from '../src/installer/bom';
import {
  missingPhotos,
  pendingUploads,
  photoFilename,
  photoStatus,
  recordPhoto,
} from '../src/installer/photos';
import {
  EMPTY_CHECKLIST,
  checklistProgress,
  defer,
  tick,
  untick,
  type Reachability,
} from '../src/installer/checklist';
import { JsonDocument, MemoryStore, namespaced } from '../src/installer/storage';
import { Outbox, describeOp, type OutboxOp, type SyncTarget } from '../src/installer/outbox';
import {
  SignOffRefused,
  editedAfterSigning,
  handoverNote,
  readiness,
  signOff,
} from '../src/installer/signoff';
import { DuplicateNode, InstallSession, pendingSummary } from '../src/installer/session';
import type { Signature, SignalReading, Survey, SwitchBoard } from '../src/installer/types';

const T0 = Date.UTC(2026, 3, 14, 3, 30, 0); // 09:00 IST.
const OFFLINE: Reachability = { hub: false, cloud: false, mains: true };
const ONLINE: Reachability = { hub: true, cloud: true, mains: true };

/** A real 32-byte ESPHome native-API key, base64. 43 characters and a pad. */
const GOOD_KEY = 'dmV5dml6LWluc3RhbGxlci10ZXN0LWtleS0zMmJ5dGU=';

function reading(overrides: Partial<SignalReading> = {}): SignalReading {
  return {
    id: 'sig1',
    location: 'DB (db_module)',
    proposedDevice: 'db_module',
    openSamples: [],
    coveredSamples: [],
    settleSeconds: 0,
    remedyQuoted: null,
    at: T0,
    ...overrides,
  };
}

function board(overrides: Partial<SwitchBoard> = {}): SwitchBoard {
  return {
    id: 'b1',
    room: 'Bed 1',
    brand: 'anchor_roma',
    size: '4M',
    boxType: 'pvc',
    clearDepthMm: 30,
    neutralPresent: true,
    earthPresent: true,
    wayCount: 4,
    waysToAutomate: 2,
    twoWaySwitching: null,
    fanRegulator: 'electronic',
    switchesNeutral: false,
    wiringCondition: 'good',
    ways: [],
    neutralRunConduitM: null,
    neutralRunCableM: null,
    chasingNeeded: null,
    makingGoodNeeded: null,
    ...overrides,
  };
}

function signature(name: string): Signature {
  return {
    name,
    strokes: [
      Array.from({ length: 12 }, (_, index) => [index / 12, 0.5] as const),
    ],
    at: T0,
  };
}

// ------------------------------------------------------------------- QR

describe('the sticker on the side of the module', () => {
  const payload = encodeDeviceQr({
    name: 'sw_bed1',
    deviceType: 'switch4',
    mac: 'A0B1C2D3E4F5',
    encryptionKey: GOOD_KEY,
  });

  it('round-trips a device through its own encoder', () => {
    const device = parseDeviceQr(payload);
    expect(device).toEqual({
      name: 'sw_bed1',
      deviceType: 'switch4',
      mac: 'A0B1C2D3E4F5',
      encryptionKey: GOOD_KEY,
      defaultHost: 'sw_bed1.local',
    });
  });

  it('rejects a single-character misread rather than provisioning a broken node', () => {
    // Exactly the failure the checksum exists for: a camera reading 8 as B in
    // the key. The node would provision and the hub would never decrypt it.
    const corrupted = payload.replace('dmV5', 'dmV6');
    expect(corrupted).not.toBe(payload);
    expect(() => parseDeviceQr(corrupted)).toThrow(QrRejected);
    try {
      parseDeviceQr(corrupted);
    } catch (error) {
      expect((error as QrRejected).reason).toBe('checksum');
      expect(adviceFor((error as QrRejected).reason)).toMatch(/misread/);
    }
  });

  it('accepts the same payload wrapped in a URL, and with scanner whitespace', () => {
    expect(parseDeviceQr(`https://veyviz.in/d/${encodeURIComponent(payload)}`).name).toBe('sw_bed1');
    expect(parseDeviceQr(`  ${payload}\n`).name).toBe('sw_bed1');
    expect(normalise(`${payload}\r\n`)).toBe(payload);
  });

  it('refuses a code from a newer sticker batch instead of guessing', () => {
    const future = payload.replace('VEYVIZ:1|', 'VEYVIZ:2|');
    expect(() => parseDeviceQr(future)).toThrow(/version 2 and this app understands version 1/);
  });

  it('refuses a device type it cannot provision', () => {
    const other = encodeDeviceQr({ name: 'x_node', deviceType: 'thermostat', mac: 'AABBCCDDEEFF' });
    expect(() => parseDeviceQr(other)).toThrow(/does not know the device type/);
  });

  it('refuses a name that would not survive being a hostname', () => {
    const bad = encodeDeviceQr({ name: 'Bed 1', deviceType: 'switch4', mac: 'AABBCCDDEEFF' });
    expect(() => parseDeviceQr(bad)).toThrow(/not a valid node name/);
  });

  it('refuses a key that is not a 32-byte base64 value', () => {
    const bad = encodeDeviceQr({
      name: 'sw_bed1',
      deviceType: 'switch4',
      mac: 'AABBCCDDEEFF',
      encryptionKey: 'tooshort',
    });
    expect(() => parseDeviceQr(bad)).toThrow(/32-byte base64/);
  });

  it('refuses anything that is not a Veyviz code at all', () => {
    expect(() => parseDeviceQr('https://example.com/promo')).toThrow(/not a Veyviz device code/);
  });

  it('has a checksum that actually changes with the input', () => {
    expect(crc16('VEYVIZ:1|N=a')).not.toBe(crc16('VEYVIZ:1|N=b'));
    expect(crc16('')).toBe('FFFF');
  });
});

// ---------------------------------------------------------------- signal

describe('the signal survey, done the way §7.1 says', () => {
  it('puts the thresholds exactly where the sheet puts them', () => {
    expect(verdictFor(PASS_DBM)).toBe('pass');
    expect(verdictFor(PASS_DBM - 1)).toBe('marginal');
    expect(verdictFor(MARGINAL_FLOOR_DBM)).toBe('marginal');
    expect(verdictFor(MARGINAL_FLOOR_DBM - 1)).toBe('fail');
  });

  it('records the worst of the readings, not the best', () => {
    expect(worst([-58, -71, -63])).toBe(-71);
    expect(worst([])).toBeNull();
  });

  it('gives no verdict at all until the method has been followed', () => {
    const two = summarise(reading({ openSamples: [-60, -61], settleSeconds: 12 }));
    expect(two.verdict).toBeNull();
    expect(two.methodProblems.join(' ')).toMatch(/only 2 of 3 readings/);

    const rushed = summarise(reading({ openSamples: [-60, -61, -62], settleSeconds: 3 }));
    expect(rushed.verdict).toBeNull();
    expect(rushed.methodProblems.join(' ')).toMatch(/settled for 3s/);

    const noCover = summarise(reading({ openSamples: [-60, -61, -62], settleSeconds: 12 }));
    expect(noCover.verdict).toBeNull();
    expect(noCover.methodProblems.join(' ')).toMatch(/cover on/);
  });

  it('judges on the covered reading, because that is what the node will have', () => {
    const summary = summarise(
      reading({
        openSamples: [-60, -61, -62],
        coveredSamples: [-80],
        settleSeconds: 12,
      }),
    );
    expect(summary.openWorstDbm).toBe(-62);
    expect(summary.effectiveDbm).toBe(-80);
    expect(summary.verdict).toBe('fail');
    expect(summary.coverPenaltyDb).toBe(18);
    expect(summary.remedy).toMatch(/Do not install here/);
  });

  it('refuses a reading that is not a WiFi reading', () => {
    expect(() => addSample(reading(), 71, 'open', T0)).toThrow(/RSSI is negative/);
    expect(() => addSample(reading(), -400, 'open', T0)).toThrow();
    expect(addSample(reading(), -66, 'open', T0).openSamples).toEqual([-66]);
  });

  it('knows which locations the sheet expects and which are missing', () => {
    const expected = expectedLocations({
      boards: ['Living'],
      presenceRooms: ['Bed 1'],
      hasDbModule: true,
      hasTank: true,
      hasGate: false,
      hasPump: true,
    });
    expect(expected).toEqual([
      'DB (db_module)',
      'Living switch board',
      'Bed 1 presence node',
      'Utility / pump room',
      'Terrace (tank sensor cable end)',
    ]);

    const status = surveyStatus(
      [reading({ openSamples: [-60, -60, -60], coveredSamples: [-64], settleSeconds: 12 })],
      expected,
    );
    expect(status.missing).toHaveLength(4);
    expect(status.clear).toBe(false);
    expect(status.summaries[0]?.verdict).toBe('pass');
  });
});

// ---------------------------------------------------------------- survey

describe('the survey sheet', () => {
  it('starts with every field null rather than absent', () => {
    const survey = blankSurvey('KL-2026-0412', T0);
    expect(survey.supply.measuredNeutralEarthVolts).toBeNull();
    expect(Object.prototype.hasOwnProperty.call(survey.supply, 'measuredNeutralEarthVolts')).toBe(true);
    expect(survey.expectations.length).toBeGreaterThan(0);
  });

  it('will not accept UNKNOWN without a reason', () => {
    const survey = blankSurvey('J1', T0);
    expect(() => markUnknown(survey, 'inverter.waveform', '   ', T0)).toThrow(/needs a reason/);
    const marked = markUnknown(survey, 'inverter.waveform', 'cupboard locked, key with owner', T0);
    expect(isMarkedUnknown(marked, 'inverter.waveform')).toBe(true);
  });

  it('counts an UNKNOWN as answered, because a blank is what the sheet forbids', () => {
    const survey = blankSurvey('J1', T0);
    const before = progress(survey).find((row) => row.section === 'inverter');
    const marked = markUnknown(survey, 'inverter.waveform', 'nameplate unreadable', T0);
    const after = progress(marked).find((row) => row.section === 'inverter');
    expect(after?.answered).toBe((before?.answered ?? 0) + 1);
    expect(after?.missing).not.toContain('inverter.waveform');
    expect(completeness(marked)).toBeGreaterThan(completeness(survey));
  });

  it('replaces a reason for the same field rather than piling them up', () => {
    let survey = blankSurvey('J1', T0);
    survey = markUnknown(survey, 'inverter.waveform', 'first reason', T0);
    survey = markUnknown(survey, 'inverter.waveform', 'second reason', T0 + 1);
    expect(survey.unknowns).toHaveLength(1);
    expect(survey.unknowns[0]?.why).toBe('second reason');
  });

  it('hashes content so an edit after signing is detectable', () => {
    const survey = blankSurvey('J1', T0);
    const before = contentHash(survey);
    // Revision and updatedAt are excluded: a save is not an edit.
    expect(contentHash({ ...survey, revision: 99, updatedAt: T0 + 5000 })).toBe(before);
    const edited = patchSection(survey, 'supply', { measuredNeutralEarthVolts: 7 }, T0);
    expect(contentHash(edited)).not.toBe(before);
  });

  it('does not let an automatic finding overwrite a surveyor’s own wording', () => {
    const survey = blankSurvey('J1', T0);
    const human = upsertFinding(
      survey,
      {
        id: 'auto-neutral-earth',
        severity: 'safety',
        text: 'I measured 7.4 V N-E at the meter and again at the DB.',
        photoNumbers: [6],
        customerTold: true,
        action: 'Told the owner; they are calling their electrician.',
        automatic: false,
      },
      T0,
    );
    const afterAuto = upsertFinding(
      human,
      {
        id: 'auto-neutral-earth',
        severity: 'safety',
        text: 'generated text',
        photoNumbers: [],
        customerTold: false,
        action: 'generated action',
        automatic: true,
      },
      T0,
    );
    expect(afterAuto.findings[0]?.text).toMatch(/I measured 7.4 V/);
    expect(afterAuto.findings[0]?.customerTold).toBe(true);
  });
});

describe('§18 expectations', () => {
  it('only requires the lines that apply to this site', () => {
    const survey = blankSurvey('J1', T0);
    const bare = applicableExpectations(survey).map((entry) => entry.id);
    expect(bare).not.toContain('modified-sine-unavailable');
    expect(bare).toContain('cloud-not-on-control-path');

    const withInverter = patchSection(
      survey,
      'inverter',
      { present: true, waveform: 'modified_sine' },
      T0,
    );
    expect(applicableExpectations(withInverter).map((entry) => entry.id)).toContain(
      'modified-sine-unavailable',
    );
  });

  it('keeps ticks when the applicable set changes underneath it', () => {
    let survey = blankSurvey('J1', T0);
    survey = setExpectation(survey, 'cloud-not-on-control-path', { said: true }, T0);
    survey = patchSection(survey, 'inverter', { present: true, waveform: 'unknown' }, T0);
    survey = reconcileExpectations(survey);
    const cloud = survey.expectations.find((entry) => entry.id === 'cloud-not-on-control-path');
    const sine = survey.expectations.find((entry) => entry.id === 'modified-sine-unavailable');
    expect(cloud?.said).toBe(true);
    expect(sine?.applicable).toBe(true);
    expect(sine?.said).toBe(false);
  });
});

// -------------------------------------------------------------- validate

describe('measurements that become findings on their own', () => {
  it('raises a safety finding above 5 V neutral-to-earth', () => {
    const survey = patchSection(
      blankSurvey('J1', T0),
      'supply',
      { measuredNeutralEarthVolts: MAX_NEUTRAL_EARTH_VOLTS + 2.4 },
      T0,
    );
    const finding = validate(survey, T0).findings.find((entry) => entry.id === 'auto-neutral-earth');
    expect(finding?.severity).toBe('safety');
    expect(finding?.photoNumbers).toContain(6);

    const fine = patchSection(survey, 'supply', { measuredNeutralEarthVolts: 1.2 }, T0);
    expect(validate(fine, T0).findings.some((entry) => entry.id === 'auto-neutral-earth')).toBe(false);
  });

  it('raises an RCCB that does not trip on test', () => {
    const survey = patchSection(
      blankSurvey('J1', T0),
      'db',
      { rccbPresent: true, rccbTripsOnTest: false },
      T0,
    );
    expect(
      validate(survey, T0).findings.find((entry) => entry.id === 'auto-rccb-no-trip')?.severity,
    ).toBe('safety');
  });

  it('blocks a tank sensor inside its blind zone or past its range', () => {
    const near = patchSection(
      blankSurvey('J1', T0),
      'water',
      { sensorToMaxWaterCm: TANK_MIN_CM - 5, sensorToBottomCm: 200 },
      T0,
    );
    expect(blockersFor(validate(near, T0), 'quote').map((entry) => entry.id)).toContain(
      'tank-near-limit',
    );

    const far = patchSection(
      blankSurvey('J1', T0),
      'water',
      { sensorToMaxWaterCm: 40, sensorToBottomCm: TANK_MAX_CM + 20 },
      T0,
    );
    expect(blockersFor(validate(far, T0), 'quote').map((entry) => entry.id)).toContain(
      'tank-far-limit',
    );

    const ok = patchSection(
      blankSurvey('J1', T0),
      'water',
      { sensorToMaxWaterCm: 35, sensorToBottomCm: 220 },
      T0,
    );
    expect(validate(ok, T0).blockers.filter((entry) => entry.id.startsWith('tank-'))).toHaveLength(0);
  });

  it('blocks a switch box that is too shallow for the module', () => {
    const survey = setList(
      blankSurvey('J1', T0),
      'boards',
      [board({ clearDepthMm: MIN_BOX_DEPTH_MM - 3 })],
      T0,
    );
    const validation = validate(survey, T0);
    expect(validation.blockers.map((entry) => entry.id)).toContain('depth-b1');
    expect(validation.findings.find((entry) => entry.id === 'auto-depth-b1')?.photoNumbers).toContain(11);
  });

  it('raises a switched neutral and a missing earth as safety findings', () => {
    const survey = setList(
      blankSurvey('J1', T0),
      'boards',
      [board({ switchesNeutral: true, earthPresent: false })],
      T0,
    );
    const severities = validate(survey, T0)
      .findings.filter((entry) => entry.id.includes('b1'))
      .map((entry) => entry.severity);
    expect(severities).toEqual(['safety', 'safety']);
  });

  it('refuses a latching relay on a heating load, the way rule 5 does', () => {
    const survey = setList(
      blankSurvey('J1', T0),
      'boards',
      [
        board({
          ways: [
            {
              way: 4,
              description: 'Geyser',
              roomServed: 'Bath 1',
              loadType: 'geyser',
              watts: 3000,
              veyvizChannel: 1,
              relayType: 'latching',
              couldTakeAHeater: null,
            },
          ],
        }),
      ],
      T0,
    );
    const validation = validate(survey, T0);
    expect(validation.blockers.map((entry) => entry.id)).toContain('relay-b1-4');
    expect(
      validation.findings.find((entry) => entry.id === 'auto-relay-b1-4')?.text,
    ).toMatch(/holds its contact through a power cut/);
  });

  it('treats a socket that could take a heater the same way', () => {
    const survey = setList(
      blankSurvey('J1', T0),
      'boards',
      [
        board({
          ways: [
            {
              way: 2,
              description: '5A socket',
              roomServed: 'Bed 1',
              loadType: 'socket',
              watts: 1000,
              veyvizChannel: 2,
              relayType: 'latching',
              couldTakeAHeater: true,
            },
          ],
        }),
      ],
      T0,
    );
    expect(validate(survey, T0).blockers.map((entry) => entry.id)).toContain('relay-b1-2');
  });

  it('works out the DIN shortfall from what was measured', () => {
    let survey = patchSection(blankSurvey('J1', T0), 'db', { switchedCircuits: 3, freeModules: 6 }, T0);
    expect(requiredDinModules(survey)).toBe(6 + 6 + 1);
    expect(validate(survey, T0).blockers.map((entry) => entry.id)).toContain('din-shortfall');

    survey = patchSection(survey, 'db', { freeModules: 20 }, T0);
    expect(validate(survey, T0).blockers.map((entry) => entry.id)).not.toContain('din-shortfall');
  });

  it('will not let the changeover-neutral question be left unanswered', () => {
    const survey = patchSection(blankSurvey('J1', T0), 'inverter', { present: true }, T0);
    const validation = validate(survey, T0);
    expect(validation.blockers.map((entry) => entry.id)).toContain('changeover-neutral');
    expect(
      validation.findings.find((entry) => entry.id === 'auto-changeover-unknown')?.action,
    ).toMatch(/fictitious grid voltage/);
  });

  it('defaults an undetermined waveform to modified sine, as the sheet says', () => {
    const survey = patchSection(
      blankSurvey('J1', T0),
      'inverter',
      { present: true, waveform: 'unknown', changeoverSwitchesNeutral: 'single_pole' },
      T0,
    );
    expect(
      validate(survey, T0).findings.find((entry) => entry.id === 'auto-waveform-unknown')?.text,
    ).toMatch(/default assumption/);
  });

  it('blocks the edge-vision quote when a camera cannot be read', () => {
    const survey = setList(
      blankSurvey('J1', T0),
      'cameras',
      [
        {
          index: 1,
          location: 'Till 1',
          makeModel: 'CP Plus',
          resolution: '2MP',
          power: 'poe',
          rtspReachable: false,
          credentialsAvailable: false,
          onvif: null,
          notes: null,
        },
      ],
      T0,
    );
    expect(validate(survey, T0).blockers.map((entry) => entry.id)).toContain('rtsp');
  });

  it('treats a silently blank critical field as a paperwork blocker', () => {
    const survey = blankSurvey('J1', T0);
    const ids = validate(survey, T0).blockers.map((entry) => entry.id);
    expect(ids).toContain('unanswered-supply.phaseConfig');

    const marked = markUnknown(survey, 'supply.phaseConfig', 'meter box padlocked', T0);
    expect(validate(marked, T0).blockers.map((entry) => entry.id)).not.toContain(
      'unanswered-supply.phaseConfig',
    );
  });
});

// ------------------------------------------------------------------- BOM

describe('the bill of materials, derived', () => {
  it('adds an antenna kit for a metal board without being asked', () => {
    const survey = patchSection(blankSurvey('J1', T0), 'db', { enclosure: 'metal' }, T0);
    const kit = deriveBom(survey).find((entry) => entry.device === 'External antenna kit');
    expect(kit?.quantity).toBe(1);
    expect(kit?.because).toMatch(/enclosure is metal/);
  });

  it('adds a router UPS when the router is not backed', () => {
    const survey = patchSection(
      blankSurvey('J1', T0),
      'network',
      { routerOnInverterRail: false, routerHasOwnUps: false },
      T0,
    );
    expect(deriveBom(survey).some((entry) => entry.device === 'Router UPS')).toBe(true);
  });

  it('counts contactors from the circuits marked for switching', () => {
    const survey = patchSection(blankSurvey('J1', T0), 'db', { switchedCircuits: 3 }, T0);
    const contactor = deriveBom(survey).find((entry) => entry.device === '25 A 2-pole contactor');
    expect(contactor?.quantity).toBe(3);
  });

  it('counts one switch module per board that has ways to automate', () => {
    const survey = setList(
      blankSurvey('J1', T0),
      'boards',
      [board({ id: 'b1' }), board({ id: 'b2', room: 'Living' }), board({ id: 'b3', waysToAutomate: 0 })],
      T0,
    );
    const module = deriveBom(survey).find((entry) => entry.device.startsWith('Switch module'));
    expect(module?.quantity).toBe(2);
  });

  it('names the gaps that stop it being complete', () => {
    const gaps = bomGaps(blankSurvey('J1', T0));
    expect(gaps.join(' ')).toMatch(/free DIN width is not recorded/);
    expect(gaps.join(' ')).toMatch(/no count of circuits to switch/);
  });

  it('always includes exactly one hub', () => {
    const hubs = deriveBom(blankSurvey('J1', T0)).filter((entry) => entry.device === 'Hub');
    expect(hubs).toHaveLength(1);
  });
});

// ---------------------------------------------------------------- photos

describe('§15 photographs', () => {
  it('names files the way the sheet mandates', () => {
    expect(photoFilename('KL-2026-0412', 2, 'db-cover-off')).toBe(
      'KL-2026-0412_02_db-cover-off.jpg',
    );
    expect(photoFilename('KL/2026', 11, 'board-plate-off', 1)).toBe(
      'KL-2026_11_board-plate-off-2.jpg',
    );
  });

  it('needs one shot per switch board, not one per job', () => {
    const survey = setList(
      blankSurvey('J1', T0),
      'boards',
      [board({ id: 'b1' }), board({ id: 'b2' })],
      T0,
    );
    const plateOff = photoStatus(survey).find((entry) => entry.requirement.number === 11);
    expect(plateOff?.needed).toBe(2);
    expect(plateOff?.satisfied).toBe(false);
  });

  it('does not ask for inverter photographs at a house with no inverter', () => {
    const survey = patchSection(blankSurvey('J1', T0), 'inverter', { present: false }, T0);
    expect(photoStatus(survey).some((entry) => entry.requirement.number === 7)).toBe(false);
  });

  it('records a capture with a numbered filename and leaves it un-uploaded', () => {
    const survey = blankSurvey('KL-1', T0);
    const first = recordPhoto(survey, { number: 2, localUri: 'file:///a.jpg', takenAt: T0 });
    expect(first.filename).toBe('KL-1_02_db-cover-off.jpg');
    expect(first.uploaded).toBe(false);

    const withOne = setList(survey, 'photos', [first], T0);
    const second = recordPhoto(withOne, { number: 2, localUri: 'file:///b.jpg', takenAt: T0 });
    expect(second.filename).toBe('KL-1_02_db-cover-off-2.jpg');
    expect(pendingUploads(setList(withOne, 'photos', [first, second], T0))).toHaveLength(2);
  });

  it('refuses a photograph that is not on the list', () => {
    expect(() =>
      recordPhoto(blankSurvey('J1', T0), { number: 99, localUri: 'file:///x.jpg', takenAt: T0 }),
    ).toThrow(/not on the §15 list/);
  });

  it('reports what is missing', () => {
    expect(missingPhotos(blankSurvey('J1', T0)).length).toBeGreaterThan(0);
  });
});

// -------------------------------------------------------------- checklist

describe('the commissioning checklist', () => {
  const survey = blankSurvey('J1', T0);

  it('marks the local checks doable with nothing reachable at all', () => {
    const rows = checklistProgress(survey, EMPTY_CHECKLIST, OFFLINE).rows;
    const wallSwitch = rows.find((row) => row.item.id === 'wall-switch-hub-off');
    expect(wallSwitch?.doableNow).toBe(true);
    expect(wallSwitch?.item.needs).toBe('none');
  });

  it('says a hub check is waiting rather than failed, and says it can wait', () => {
    const row = checklistProgress(survey, EMPTY_CHECKLIST, OFFLINE).rows.find(
      (candidate) => candidate.item.id === 'hub-sees-devices',
    );
    expect(row?.doableNow).toBe(false);
    expect(row?.whyNotNow).toMatch(/can be left for later/);
    // It blocks handover even so: it is deferrable in the sense of "not now",
    // not in the sense of "not at all".
    expect(row?.item.blocking).toBe(true);
  });

  it('says the same about a cloud check, and that the house works without it', () => {
    const row = checklistProgress(survey, EMPTY_CHECKLIST, OFFLINE).rows.find(
      (candidate) => candidate.item.id === 'site-registered',
    );
    expect(row?.whyNotNow).toMatch(/house works completely without it/);
  });

  it('refuses to defer a check that blocks handover', () => {
    expect(() => defer(EMPTY_CHECKLIST, 'wall-switch-hub-off', 'no time')).toThrow(
      /cannot be left for later/,
    );
  });

  it('refuses to defer anything without a reason', () => {
    expect(() => defer(EMPTY_CHECKLIST, 'site-registered', '   ')).toThrow(/say why/);
  });

  it('parks a non-blocking check with its reason', () => {
    const state = defer(EMPTY_CHECKLIST, 'site-registered', 'broadband installed Thursday');
    const row = checklistProgress(survey, state, OFFLINE).rows.find(
      (candidate) => candidate.item.id === 'site-registered',
    );
    expect(row?.deferred).toBe(true);
    expect(row?.deferralReason).toBe('broadband installed Thursday');
  });

  it('ticks, unticks, and reports what still blocks', () => {
    let state = EMPTY_CHECKLIST;
    const blockingIds = checklistProgress(survey, state, ONLINE).blockers.map((row) => row.item.id);
    expect(blockingIds.length).toBeGreaterThan(0);
    for (const id of blockingIds) {
      state = tick(state, id, T0);
    }
    expect(checklistProgress(survey, state, ONLINE).complete).toBe(true);

    state = untick(state, blockingIds[0]!);
    expect(checklistProgress(survey, state, ONLINE).complete).toBe(false);
  });

  it('drops a deferral when the item is actually done', () => {
    const parked = defer(EMPTY_CHECKLIST, 'site-registered', 'Thursday');
    const done = tick(parked, 'site-registered', T0);
    expect(done.deferred['site-registered']).toBeUndefined();
  });
});

// ---------------------------------------------------------------- storage

describe('local storage', () => {
  it('namespaces one job away from another', async () => {
    const store = new MemoryStore();
    const jobA = namespaced(store, 'job:A');
    const jobB = namespaced(store, 'job:B');
    await jobA.set('survey', '{"a":1}');
    await jobB.set('survey', '{"b":2}');
    expect(await jobA.get('survey')).toBe('{"a":1}');
    expect(await jobA.keys()).toEqual(['survey']);
    expect(await store.keys()).toEqual(['job:A:survey', 'job:B:survey']);
  });

  it('survives corrupt JSON instead of crash-looping in the customer’s kitchen', async () => {
    const store = new MemoryStore();
    await store.set('survey', '{not json');
    const problems: string[] = [];
    const doc = new JsonDocument<Survey>(store, 'survey', (raw) => problems.push(raw));
    expect(await doc.read()).toBeNull();
    expect(problems).toHaveLength(1);
    // The unreadable text is kept so the office can recover what was typed.
    expect(await store.get('survey.corrupt')).toBe('{not json');
  });
});

// ----------------------------------------------------------------- outbox

class FakeSync implements SyncTarget {
  readonly sent: OutboxOp[] = [];
  hub = true;
  cloud = true;
  failOn: string | null = null;

  reachable(target: 'hub' | 'cloud'): boolean {
    return target === 'hub' ? this.hub : this.cloud;
  }

  async send(op: OutboxOp): Promise<void> {
    if (this.failOn === op.id) {
      throw new Error('the hub refused it');
    }
    this.sent.push(op);
  }
}

describe('the outbox', () => {
  async function seeded(): Promise<{ outbox: Outbox; store: MemoryStore }> {
    const store = new MemoryStore();
    const outbox = new Outbox(store);
    await outbox.load();
    return { outbox, store };
  }

  it('survives the phone being killed', async () => {
    const { outbox, store } = await seeded();
    await outbox.enqueue({
      id: 'provision_device:sw_bed1',
      kind: 'provision_device',
      target: 'hub',
      payload: { name: 'sw_bed1' },
      at: T0,
      after: [],
    });

    const reopened = new Outbox(store);
    await reopened.load();
    expect(reopened.size).toBe(1);
    expect(describeOp(reopened.snapshot().ops[0]!)).toBe('Add sw_bed1 to the hub');
  });

  it('replaces rather than duplicates when the same action is redone', async () => {
    const { outbox } = await seeded();
    const base = {
      id: 'assign_room:sw_bed1',
      kind: 'assign_room' as const,
      target: 'hub' as const,
      at: T0,
      after: [],
    };
    await outbox.enqueue({ ...base, payload: { name: 'sw_bed1', room: 'Bed 2' } });
    await outbox.enqueue({ ...base, payload: { name: 'sw_bed1', room: 'Bed 1' } });
    expect(outbox.size).toBe(1);
    expect(outbox.snapshot().ops[0]?.payload['room']).toBe('Bed 1');
  });

  it('holds everything when nothing is reachable, and loses nothing', async () => {
    const { outbox } = await seeded();
    const sync = new FakeSync();
    sync.hub = false;
    sync.cloud = false;
    await outbox.enqueue({
      id: 'provision_device:a',
      kind: 'provision_device',
      target: 'hub',
      payload: { name: 'a' },
      at: T0,
      after: [],
    });
    const result = await outbox.drain(sync);
    expect(result).toEqual({ sent: 0, remaining: 1 });
    expect(sync.sent).toHaveLength(0);
  });

  it('sends to the hub even when there is no internet', async () => {
    const { outbox } = await seeded();
    const sync = new FakeSync();
    sync.cloud = false;
    await outbox.enqueue({
      id: 'provision_device:a',
      kind: 'provision_device',
      target: 'hub',
      payload: { name: 'a' },
      at: T0,
      after: [],
    });
    await outbox.enqueue({
      id: 'commission_step:site-registered',
      kind: 'commission_step',
      target: 'cloud',
      payload: { label: 'Site registered' },
      at: T0,
      after: [],
    });
    const result = await outbox.drain(sync);
    expect(result).toEqual({ sent: 1, remaining: 1 });
    expect(sync.sent.map((op) => op.target)).toEqual(['hub']);
  });

  it('keeps a room assignment behind the device that has to exist first', async () => {
    const { outbox } = await seeded();
    const sync = new FakeSync();
    await outbox.enqueue({
      id: 'assign_room:a',
      kind: 'assign_room',
      target: 'hub',
      payload: { name: 'a', room: 'Bed 1' },
      at: T0,
      after: ['provision_device:a'],
    });
    await outbox.enqueue({
      id: 'provision_device:a',
      kind: 'provision_device',
      target: 'hub',
      payload: { name: 'a' },
      at: T0,
      after: [],
    });
    await outbox.drain(sync);
    expect(sync.sent.map((op) => op.id)).toEqual(['provision_device:a', 'assign_room:a']);
  });

  it('stops at the first refusal and counts the attempt', async () => {
    const { outbox } = await seeded();
    const sync = new FakeSync();
    sync.failOn = 'provision_device:a';
    await outbox.enqueue({
      id: 'provision_device:a',
      kind: 'provision_device',
      target: 'hub',
      payload: { name: 'a' },
      at: T0,
      after: [],
    });
    await outbox.enqueue({
      id: 'provision_device:b',
      kind: 'provision_device',
      target: 'hub',
      payload: { name: 'b' },
      at: T0,
      after: [],
    });
    await outbox.drain(sync);
    expect(sync.sent).toHaveLength(0);
    expect(outbox.snapshot().ops[0]?.attempts).toBe(1);
    expect(outbox.snapshot().ops[0]?.lastError).toBe('the hub refused it');

    sync.failOn = null;
    await outbox.drain(sync);
    expect(sync.sent.map((op) => op.id)).toEqual(['provision_device:a', 'provision_device:b']);
    expect(outbox.size).toBe(0);
  });
});

// ---------------------------------------------------------------- session

describe('a whole provisioning run with no network at all', () => {
  async function session(): Promise<{ install: InstallSession; store: MemoryStore }> {
    const store = new MemoryStore();
    const install = new InstallSession({ jobId: 'KL-2026-0412', store, now: () => T0 });
    await install.load();
    install.setReachability(OFFLINE);
    return { install, store };
  }

  const payload = encodeDeviceQr({
    name: 'sw_bed1',
    deviceType: 'switch4',
    mac: 'A0B1C2D3E4F5',
    encryptionKey: GOOD_KEY,
  });

  it('scans, names a room, measures signal and queues the hub write — all offline', async () => {
    const { install } = await session();
    const sync = new FakeSync();
    sync.hub = false;
    sync.cloud = false;

    const node = await install.scan(payload);
    expect(node.name).toBe('sw_bed1');
    expect(node.acceptedByHub).toBe(false);

    await install.assignRoom('sw_bed1', 'Bed 1');
    expect(install.snapshot().nodes[0]?.room).toBe('Bed 1');

    await install.recordSignal('sw_bed1', -60, 'open', 12);
    await install.recordSignal('sw_bed1', -66, 'open', 12);
    await install.recordSignal('sw_bed1', -62, 'open', 12);
    const summary = await install.recordSignal('sw_bed1', -70, 'covered', 12);
    expect(summary.verdict).toBe('marginal');
    expect(summary.effectiveDbm).toBe(-70);

    await install.commitToHub('sw_bed1');
    const drained = await install.sync(sync);
    // The room assignment and the device itself, both held on the phone.
    expect(drained).toEqual({ sent: 0, remaining: 2 });
    expect(pendingSummary(install.snapshot(), install.outbox.snapshot().ops)).toMatch(
      /waiting for the hub/,
    );
  });

  it('sends everything, in order, the moment the hub turns up', async () => {
    const { install } = await session();
    const sync = new FakeSync();
    sync.hub = false;
    sync.cloud = false;

    await install.scan(payload);
    await install.assignRoom('sw_bed1', 'Bed 1');
    await install.commitToHub('sw_bed1');
    await install.sync(sync);
    expect(sync.sent).toHaveLength(0);

    sync.hub = true;
    install.setReachability({ hub: true, cloud: false, mains: true });
    await install.sync(sync);
    expect(sync.sent.map((op) => op.id)).toEqual([
      'provision_device:sw_bed1',
      'assign_room:sw_bed1',
    ]);
    expect(install.snapshot().nodes[0]?.acceptedByHub).toBe(true);
  });

  it('will not send a node to the hub with no room on it', async () => {
    const { install } = await session();
    await install.scan(payload);
    await expect(install.commitToHub('sw_bed1')).rejects.toThrow(/has no room yet/);
  });

  it('refuses the same sticker twice', async () => {
    const { install } = await session();
    await install.scan(payload);
    await expect(install.scan(payload)).rejects.toThrow(DuplicateNode);
  });

  it('rejects a misread at the session boundary, not only at the screen', async () => {
    const { install } = await session();
    await expect(install.scan(payload.replace('sw_bed1', 'sw_bed2'))).rejects.toThrow(QrRejected);
  });

  it('survives the app being killed halfway through', async () => {
    const { install, store } = await session();
    await install.scan(payload);
    await install.assignRoom('sw_bed1', 'Bed 1');
    await install.recordSignal('sw_bed1', -61, 'open', 12);
    await install.tickCheck('wall-switch-hub-off');

    const reopened = new InstallSession({ jobId: 'KL-2026-0412', store, now: () => T0 });
    await reopened.load();
    const state = reopened.snapshot();
    expect(state.nodes).toHaveLength(1);
    expect(state.nodes[0]?.room).toBe('Bed 1');
    expect(state.survey.signal[0]?.openSamples).toEqual([-61]);
    expect(state.checklist.done['wall-switch-hub-off']).toBe(T0);
    expect(reopened.outbox.size).toBeGreaterThan(0);
  });

  it('says plainly that nothing is waiting when nothing is', async () => {
    const { install } = await session();
    expect(pendingSummary(install.snapshot(), [])).toBe('Nothing is waiting to be sent.');
  });
});

// --------------------------------------------------------------- sign-off

describe('handover', () => {
  /**
   * A survey with everything the gate asks for, so the gate can be tested.
   *
   * `seed` runs before the photographs are filled in, because adding a finding
   * makes photograph 24 mandatory — which is itself part of the rule under
   * test: a finding without a photograph gets argued about.
   */
  function ready(seed: (survey: Survey) => Survey = (survey) => survey): {
    survey: Survey;
    checklist: ReturnType<typeof tick>;
  } {
    let survey = blankSurvey('KL-1', T0);
    survey = patchSection(survey, 'header', { customerName: 'Sanjay Nair' }, T0);
    survey = seed(survey);
    survey = reconcileExpectations(survey);
    for (const expectation of survey.expectations) {
      survey = setExpectation(survey, expectation.id, { said: true }, T0);
    }
    // Every §15 photograph that applies to this (deliberately bare) site.
    const photos = photoStatus(survey).flatMap((status) =>
      Array.from({ length: status.needed }, (_, index) => ({
        number: status.requirement.number,
        shortName: status.requirement.shortName,
        filename: photoFilename('KL-1', status.requirement.number, status.requirement.shortName, index),
        localUri: `file:///${status.requirement.number}-${index}.jpg`,
        takenAt: T0,
        caption: null,
        findingId: null,
        uploaded: false,
      })),
    );
    survey = setList(survey, 'photos', photos, T0);

    let checklist = EMPTY_CHECKLIST;
    for (const row of checklistProgress(survey, checklist, ONLINE).blockers) {
      checklist = tick(checklist, row.item.id, T0);
    }
    return { survey, checklist };
  }

  it('refuses while anything is outstanding', () => {
    const bare = blankSurvey('KL-1', T0);
    expect(() =>
      signOff(bare, EMPTY_CHECKLIST, ONLINE, {
        surveyor: signature('Rahul'),
        customer: signature('Sanjay'),
        quoteReference: null,
        targetInstallDate: null,
        at: T0,
      }),
    ).toThrow(SignOffRefused);
    const state = readiness(bare, EMPTY_CHECKLIST, ONLINE);
    expect(state.ok).toBe(false);
    expect(state.blockers.some((blocker) => blocker.id === 'customer-name')).toBe(true);
  });

  it('will not sign while a safety finding has not been said out loud', () => {
    const { survey, checklist } = ready((base) =>
      upsertFinding(
        base,
        {
          id: 'auto-neutral-earth',
          severity: 'safety',
          text: 'N-E measured 7.4 V',
          photoNumbers: [6],
          customerTold: false,
          action: 'Quote an earth improvement',
          automatic: true,
        },
        T0,
      ),
    );
    const state = readiness(survey, checklist, ONLINE);
    expect(state.ok).toBe(false);
    expect(state.blockers.some((blocker) => blocker.id.startsWith('finding-'))).toBe(true);

    const told = upsertFinding(
      survey,
      { ...survey.findings[0]!, customerTold: true, automatic: false },
      T0,
    );
    expect(readiness(told, checklist, ONLINE).ok).toBe(true);
  });

  it('will not sign while a safety finding has no photograph against it', () => {
    const { survey, checklist } = ready((base) =>
      upsertFinding(
        base,
        {
          id: 'auto-socket-no-earth',
          severity: 'safety',
          text: 'A socket tested with no earth',
          photoNumbers: [],
          customerTold: true,
          action: null,
          automatic: true,
        },
        T0,
      ),
    );
    const state = readiness(survey, checklist, ONLINE);
    expect(state.blockers.some((blocker) => blocker.id.startsWith('finding-photo-'))).toBe(true);
  });

  it('will not sign while an applicable §18 line is unticked', () => {
    const { survey, checklist } = ready();
    const untold = setExpectation(survey, 'switches-become-toggle', { said: false }, T0);
    expect(readiness(untold, checklist, ONLINE).ok).toBe(false);
  });

  it('signs with no hub and no internet at all', () => {
    const { survey, checklist } = ready();
    // Every blocking check on this bare site is a local one, so the gate opens
    // even with nothing reachable. That is the whole point of the shell.
    const state = readiness(survey, checklist, OFFLINE);
    expect(state.ok).toBe(true);

    const signed = signOff(survey, checklist, OFFLINE, {
      surveyor: signature('Rahul'),
      customer: signature('Sanjay Nair'),
      quoteReference: 'Q-4412',
      targetInstallDate: '2026-04-22',
      at: T0 + 60_000,
    });
    expect(signed.signOff?.contentHash).toHaveLength(16);
    expect(signed.signOff?.quoteReference).toBe('Q-4412');
    expect(editedAfterSigning(signed)).toBe(false);
  });

  it('detects an edit made after the customer signed', () => {
    const { survey, checklist } = ready();
    const signed = signOff(survey, checklist, OFFLINE, {
      surveyor: signature('Rahul'),
      customer: signature('Sanjay Nair'),
      quoteReference: null,
      targetInstallDate: null,
      at: T0,
    });
    const edited = patchSection(signed, 'supply', { measuredNeutralEarthVolts: 2 }, T0 + 1);
    expect(editedAfterSigning(edited)).toBe(true);
  });

  it('rejects a tap as a signature', () => {
    const { survey, checklist } = ready();
    expect(() =>
      signOff(survey, checklist, OFFLINE, {
        surveyor: { name: 'Rahul', strokes: [[[0.5, 0.5]]], at: T0 },
        customer: signature('Sanjay'),
        quoteReference: null,
        targetInstallDate: null,
        at: T0,
      }),
    ).toThrow(/a tap, not a signature/);
  });

  it('rejects a signature with no name against it', () => {
    const { survey, checklist } = ready();
    expect(() =>
      signOff(survey, checklist, OFFLINE, {
        surveyor: signature('  '),
        customer: signature('Sanjay'),
        quoteReference: null,
        targetInstallDate: null,
        at: T0,
      }),
    ).toThrow(/no name against it/);
  });

  it("puts what is still owed on the customer's copy", () => {
    const { survey } = ready();
    let checklist = EMPTY_CHECKLIST;
    for (const row of checklistProgress(survey, checklist, ONLINE).blockers) {
      checklist = tick(checklist, row.item.id, T0);
    }
    checklist = defer(checklist, 'site-registered', 'broadband is installed on Thursday');
    const state = readiness(survey, checklist, OFFLINE);
    const note = handoverNote(survey, state);
    expect(state.ok).toBe(true);
    expect(note).toMatch(/Still to do, and why it is waiting/);
    expect(note).toMatch(/broadband is installed on Thursday/);
    expect(note).toMatch(/Control never traverses the cloud/);
  });
});
