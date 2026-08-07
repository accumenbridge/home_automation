/**
 * Turning measurements into findings, automatically.
 *
 * The paper sheet says, in several places, that a particular reading "is a
 * finding, not a note". A surveyor at the end of a ninety-minute survey in a
 * hot distribution cupboard will not remember all of them, and a finding that
 * is not written down is one that gets argued about later at the customer's
 * expense. So every stated threshold in `docs/install-survey.md` is checked
 * here and raised as a {@link Finding} with `automatic: true`.
 *
 * Automatic findings never overwrite a human's wording (see
 * `survey.ts::upsertFinding`); they only ensure the row exists.
 *
 * The other half of this file is {@link blockers}: things that stop the job
 * being *quoted* or *signed off*, as opposed to things that are merely wrong
 * with the house. The distinction matters because a Veyviz install is often not
 * the right time to fix somebody's earthing, but it is always the right time to
 * tell them about it.
 */

import { summarise } from './signal';
import type { Finding, Survey } from './types';

/** JSN-SR04T limits, from `sim/devices/utility_node.py` and the sheet. */
export const TANK_MIN_CM = 20;
export const TANK_MAX_CM = 400;
/** A Veyviz switch module needs this much clear depth behind the plate. */
export const MIN_BOX_DEPTH_MM = 25;
/** Above this, the neutral is borrowed or the earth is poor. Safety, always. */
export const MAX_NEUTRAL_EARTH_VOLTS = 5;
/** The daylight-suppression rule's threshold. */
export const DAYLIGHT_LUX = 300;
/** DIN modules the Veyviz enclosure occupies. Budget six. */
export const VEYVIZ_DIN_MODULES = 6;

export interface Blocker {
  readonly id: string;
  readonly what: string;
  /** What has to happen before this stops blocking. */
  readonly remedy: string;
  /** `quote` blocks pricing; `install` blocks fitting; `signoff` blocks handover. */
  readonly stops: 'quote' | 'install' | 'signoff';
}

export interface Validation {
  readonly findings: readonly Finding[];
  readonly blockers: readonly Blocker[];
}

/**
 * Every automatic finding this survey earns, plus everything that blocks.
 *
 * Pure: it reads the survey and returns what it deduced. The caller merges the
 * findings in (so a surveyor's own wording survives) and shows the blockers.
 */
export function validate(survey: Survey, at: number): Validation {
  const findings: Finding[] = [];
  const blockers: Blocker[] = [];

  const finding = (
    id: string,
    severity: Finding['severity'],
    text: string,
    action: string,
    photoNumbers: readonly number[] = [],
  ): void => {
    findings.push({
      id,
      severity,
      text,
      action,
      photoNumbers: [...photoNumbers],
      customerTold: false,
      automatic: true,
    });
  };

  // ---------------------------------------------------------------- §1, §3
  const neutralEarth =
    survey.supply.measuredNeutralEarthVolts ?? survey.earthing.neutralEarthVolts;
  if (neutralEarth !== null && neutralEarth > MAX_NEUTRAL_EARTH_VOLTS) {
    finding(
      'auto-neutral-earth',
      'safety',
      `Neutral-to-earth measured ${neutralEarth} V, above the ${MAX_NEUTRAL_EARTH_VOLTS} V ` +
        'threshold. That means a poor earth or a borrowed neutral. It will make voltage ' +
        'and power readings wander, and it is a safety matter regardless of Veyviz.',
      'Photograph the earth bar, tell the customer before leaving, and quote an earth ' +
        'improvement.',
      [6],
    );
  }
  if (survey.db.rccbPresent === false) {
    finding(
      'auto-no-rccb',
      'safety',
      'There is no RCCB on the incoming supply.',
      'Raise it with the customer regardless of the Veyviz job, and quote one.',
      [4],
    );
  }
  if (survey.db.rccbPresent === true && survey.db.rccbTripsOnTest === false) {
    finding(
      'auto-rccb-no-trip',
      'safety',
      'The RCCB did not trip when its test button was pressed. It is not protecting anybody.',
      'Tell the customer verbally before leaving. Quote a replacement.',
      [4],
    );
  }
  if (survey.earthing.socketTester === 'no_earth') {
    finding(
      'auto-socket-no-earth',
      'safety',
      'A socket tested with no earth.',
      'Flag to the customer; the house needs an electrician before automation is added.',
      [6],
    );
  }
  if (survey.earthing.socketTester === 'reversed') {
    finding(
      'auto-socket-reversed',
      'safety',
      'A socket tested live-neutral reversed.',
      'Correct before fitting anything downstream of it.',
      [6],
    );
  }

  // ------------------------------------------------------------------- §4
  if (survey.inverter.present === true) {
    if (survey.inverter.waveform === 'modified_sine') {
      finding(
        'auto-modified-sine',
        'degrades_feature',
        'The inverter is modified sine. During every outage, voltage, power and energy ' +
          'read as unavailable; current and control are unaffected.',
        'Say this at quote time, in writing. If the customer mainly wants energy ' +
          'metering, quote a pure-sine upgrade alongside.',
        [7],
      );
    }
    if (survey.inverter.waveform === 'unknown' || survey.inverter.waveform === null) {
      finding(
        'auto-waveform-unknown',
        'degrades_feature',
        'The inverter waveform could not be determined. The sheet\'s default assumption ' +
          'is modified sine, so quote and set expectations on that basis.',
        'Photograph the nameplate with the model number readable so the office can look ' +
          'it up, or book a ten-minute revisit with a true-RMS meter.',
        [7],
      );
    }
    if (survey.inverter.changeoverSwitchesNeutral === null) {
      finding(
        'auto-changeover-unknown',
        'blocks_install',
        'It is not recorded whether the changeover switches neutral as well as live. ' +
          'On a double-pole changeover the grid-side sense must be referenced to the ' +
          'grid neutral, brought in as its own conductor.',
        'Open the changeover, photograph the wiring, and record it. Getting this wrong ' +
          'produces a stable, plausible, fictitious grid voltage during every outage.',
        [8],
      );
      blockers.push({
        id: 'changeover-neutral',
        what: 'The changeover neutral question is unanswered.',
        remedy: 'Record single-pole or double-pole before the install team travels.',
        stops: 'install',
      });
    }
  }

  // ------------------------------------------------------------------- §2
  const required = requiredDinModules(survey);
  const free = survey.db.freeModules;
  if (free !== null && required > free) {
    finding(
      'auto-din-shortfall',
      'blocks_install',
      `The board needs ${required} DIN modules and has ${free} free — a shortfall of ` +
        `${required - free}.`,
      'Quote an extension box or a DB replacement. Do not send the install team with a ' +
        'contactor and no room for it.',
      [2],
    );
    blockers.push({
      id: 'din-shortfall',
      what: `${required - free} DIN modules short at the distribution board.`,
      remedy: 'Extension box or DB replacement, priced in §14.',
      stops: 'install',
    });
  }
  if (survey.db.enclosure === 'metal' && survey.db.antennaGlandSpace === false) {
    finding(
      'auto-metal-db-no-gland',
      'blocks_install',
      'The DB is metal and there is no room around it for an antenna gland. A node ' +
        'inside a metal enclosure with an internal antenna will not hold a link.',
      'Re-site the node or quote an external antenna with somewhere to put it.',
      [1],
    );
  }

  // ------------------------------------------------------------------- §6
  const nearCm = survey.water.sensorToMaxWaterCm;
  if (nearCm !== null && nearCm < TANK_MIN_CM) {
    finding(
      'auto-tank-too-close',
      'blocks_install',
      `The proposed sensor position is ${nearCm} cm above the maximum water level; the ` +
        `transducer cannot read closer than ${TANK_MIN_CM} cm. At full tank every derived ` +
        'value would go unavailable.',
      'Raise the mounting point, or accept that the tank reads unknown when full.',
      [15],
    );
    blockers.push({
      id: 'tank-near-limit',
      what: `Tank sensor would sit ${nearCm} cm from full water, inside the ${TANK_MIN_CM} cm blind zone.`,
      remedy: 'Move the mounting point higher, or drop tank sensing from the quote.',
      stops: 'quote',
    });
  }
  const farCm = survey.water.sensorToBottomCm;
  if (farCm !== null && farCm > TANK_MAX_CM) {
    finding(
      'auto-tank-too-deep',
      'blocks_install',
      `The tank is ${farCm} cm deep from the mounting point, beyond the ${TANK_MAX_CM} cm ` +
        'the transducer can see. An empty tank would read unavailable, not empty.',
      'Quote a different sensor or accept that the bottom of the tank is not measurable.',
      [15],
    );
    blockers.push({
      id: 'tank-far-limit',
      what: `Tank bottom is ${farCm} cm away, past the ${TANK_MAX_CM} cm limit.`,
      remedy: 'Different sensor, or tank sensing comes off the quote.',
      stops: 'quote',
    });
  }
  if (survey.water.ladderAccess === false) {
    finding(
      'auto-tank-access',
      'blocks_install',
      'There is no safe ladder access to the tank.',
      'Quote scaffolding. Nobody free-climbs to a terrace tank.',
      [15],
    );
  }

  // ------------------------------------------------------------------- §7
  if (survey.network.routerOnInverterRail === false && survey.network.routerHasOwnUps === false) {
    finding(
      'auto-router-unbacked',
      'degrades_feature',
      'The router is not on the inverter rail and has no UPS. Remote visibility dies in ' +
        'every outage, and every outage becomes a "the system is down" call.',
      'Quote a small router UPS. It is the cheapest line on the job and it removes a ' +
        'whole class of support ticket.',
      [19],
    );
  }
  for (const reading of survey.signal) {
    const summary = summarise(reading);
    if (summary.verdict === 'fail') {
      finding(
        `auto-signal-${reading.id}`,
        'blocks_install',
        `${reading.location} measured ${summary.effectiveDbm} dBm, below -75 dBm. A node ` +
          'here will not hold a link.',
        summary.remedy ?? 'Quote an AP, a mesh node or an external antenna.',
      );
      blockers.push({
        id: `signal-${reading.id}`,
        what: `${reading.location} fails the signal survey at ${summary.effectiveDbm} dBm.`,
        remedy: 'Mesh node, AP or external antenna, quoted in §14.',
        stops: 'install',
      });
    }
  }

  // ------------------------------------------------------------------- §8
  for (const board of survey.boards) {
    const where = board.room ?? board.id;
    if (board.clearDepthMm !== null && board.clearDepthMm < MIN_BOX_DEPTH_MM) {
      finding(
        `auto-depth-${board.id}`,
        'blocks_install',
        `${where} has ${board.clearDepthMm} mm clear depth behind the plate; a module ` +
          `needs ${MIN_BOX_DEPTH_MM} mm.`,
        'Quote a deeper back box, or drop this board from the scope.',
        [11],
      );
      blockers.push({
        id: `depth-${board.id}`,
        what: `${where}: ${board.clearDepthMm} mm behind the plate.`,
        remedy: `A deeper back box, or this board comes out of the scope.`,
        stops: 'install',
      });
    }
    if (board.neutralPresent === false) {
      finding(
        `auto-no-neutral-${board.id}`,
        'blocks_install',
        `${where} has no neutral in the box.`,
        'Price the conduit, the cable, the chasing and the making good here, on site. ' +
          'Discovering it on install day is a variation order.',
        [11],
      );
    }
    if (board.switchesNeutral === true) {
      finding(
        `auto-switched-neutral-${board.id}`,
        'safety',
        `${where} switches the neutral instead of the live on at least one way.`,
        'Must be corrected before anything is fitted. Tell the customer.',
        [11],
      );
    }
    if (board.earthPresent === false) {
      finding(
        `auto-no-earth-${board.id}`,
        'safety',
        `${where} has no earth in the switch box.`,
        'Raise as a safety finding regardless of the Veyviz job.',
        [11],
      );
    }
    for (const way of board.ways) {
      const heaterish =
        way.loadType === 'geyser' || way.loadType === 'motor' || way.couldTakeAHeater === true;
      if (heaterish && way.relayType === 'latching') {
        finding(
          `auto-relay-${board.id}-${way.way}`,
          'safety',
          `${where} way ${way.way} (${way.description ?? way.loadType ?? 'load'}) is marked ` +
            'for a latching relay. A latching relay holds its contact through a power cut, ' +
            'which is right for a light and dangerous for a heating load in an empty house.',
          'Change it to fail-open, channel 4.',
        );
        blockers.push({
          id: `relay-${board.id}-${way.way}`,
          what: `${where} way ${way.way} is specified latching on a heating or motor load.`,
          remedy: 'Fail-open, channel 4. Firmware will refuse the unsafe configuration anyway.',
          stops: 'quote',
        });
      }
    }
  }

  // ------------------------------------------------------------------- §9
  for (const room of survey.rooms) {
    if (room.farWallPartition === 'thin' && room.personBeyond === true && room.mitigation === null) {
      finding(
        `auto-thin-partition-${room.id}`,
        'degrades_feature',
        `${room.room} has a thin far wall with somebody living behind it. mmWave passes ` +
          'through drywall and thin block, so the node will see the neighbour.',
        'Limit the range short of the wall, re-aim at masonry, or quote per-zone tuning ' +
          'time at commissioning. Whichever it is, it goes in the quote.',
        [18],
      );
    }
    if (room.daytimeLuxAtNode !== null && room.daytimeLuxAtNode < DAYLIGHT_LUX) {
      finding(
        `auto-dim-room-${room.id}`,
        'degrades_feature',
        `${room.room} measures ${room.daytimeLuxAtNode} lx at the node position in daylight, ` +
          `below the ${DAYLIGHT_LUX} lx daylight-suppression threshold. Its lights will come ` +
          'on in the afternoon and the customer will call it a fault.',
        'Set the expectation, or configure a lower threshold for this room at commissioning.',
      );
    }
  }

  // ------------------------------------------------------------------- §5
  for (const ac of survey.loads.acs) {
    if (ac.worksFromNodePosition === false) {
      finding(
        `auto-ir-blocked-${ac.index}`,
        'blocks_install',
        `AC ${ac.index} in ${ac.room ?? 'a room'} does not respond to a remote from the ` +
          'proposed node position.',
        'Move the node, or quote an IR blaster with line of sight.',
        [16],
      );
    }
    if (ac.circuitMetered === false) {
      finding(
        `auto-ir-unmetered-${ac.index}`,
        'degrades_feature',
        `AC ${ac.index} is not on a metered circuit. IR is one-way, so a lost command ` +
          'cannot be detected and cannot be retried.',
        "Record it: this customer's \"AC not responding\" complaints will be undiagnosable.",
      );
    }
  }

  // ------------------------------------------------------------------ §12
  const cameras = survey.cameras;
  if (cameras.length > 0) {
    const unusable = cameras.filter(
      (camera) => camera.rtspReachable === false || camera.credentialsAvailable === false,
    );
    if (unusable.length > 0) {
      finding(
        'auto-rtsp-unreachable',
        'blocks_install',
        `${unusable.length} camera(s) have no reachable RTSP stream or no credentials. ` +
          'Edge vision cannot be quoted for them.',
        'Say so before the customer pays for it. Get the CCTV installer on the phone now.',
        [23],
      );
      blockers.push({
        id: 'rtsp',
        what: `${unusable.length} camera(s) cannot be read.`,
        remedy: 'Credentials from the CCTV installer, or those cameras come out of scope.',
        stops: 'quote',
      });
    }
  }

  // ------------------------------------------------------------------ §11
  if (survey.gate !== null && survey.gate.dryContactInputs === false) {
    finding(
      'auto-gate-no-dry-contact',
      'blocks_install',
      'The gate controller has no dry-contact OPEN/CLOSE inputs. That is the whole ' +
        'feasibility question for a Gate install.',
      'Quote a controller replacement, or withdraw Gate from this site.',
      [21],
    );
    blockers.push({
      id: 'gate-dry-contact',
      what: 'No dry-contact inputs on the gate controller.',
      remedy: 'Replace the controller, or Gate comes off the quote.',
      stops: 'quote',
    });
  }

  // ------------------------------------------------- unanswered, not unknown
  for (const item of unansweredCritical(survey)) {
    blockers.push(item);
  }

  findings.sort((a, b) => a.id.localeCompare(b.id));
  blockers.sort((a, b) => a.id.localeCompare(b.id));
  void at;
  return { findings, blockers };
}

/**
 * DIN modules the job needs, from §2.2.
 *
 * Veyviz enclosure (budget 6) + two per switched circuit for the contactor + one
 * for the dedicated supply MCB.
 */
export function requiredDinModules(survey: Survey): number {
  const contactors = (survey.db.switchedCircuits ?? 0) * 2;
  return VEYVIZ_DIN_MODULES + contactors + 1;
}

/**
 * Fields that may not be left merely blank.
 *
 * The sheet's rule is that a blank reads as "no" to whoever prices the job, so
 * a critical field that is neither answered nor explicitly marked UNKNOWN is a
 * blocker on submitting the survey — not on the install, on the *paperwork*.
 */
function unansweredCritical(survey: Survey): Blocker[] {
  const out: Blocker[] = [];
  const unknown = new Set(survey.unknowns.map((note) => note.field));
  const require = (field: string, value: unknown, what: string): void => {
    if (value === null && !unknown.has(field)) {
      out.push({
        id: `unanswered-${field}`,
        what,
        remedy: `Answer it, or mark ${field} UNKNOWN with a reason. A blank reads as "no".`,
        stops: 'signoff',
      });
    }
  };
  require('supply.phaseConfig', survey.supply.phaseConfig, 'Single-phase or three-phase is not recorded.');
  require('supply.measuredNeutralEarthVolts', survey.supply.measuredNeutralEarthVolts, 'Neutral-to-earth voltage was not measured.');
  require('db.freeModules', survey.db.freeModules, 'Free DIN width at the board is not recorded.');
  require('db.rccbPresent', survey.db.rccbPresent, 'Whether there is an RCCB is not recorded.');
  require('inverter.present', survey.inverter.present, 'Whether there is an inverter is not recorded.');
  require('network.routerOnInverterRail', survey.network.routerOnInverterRail, 'Whether the router is backed up is not recorded.');
  return out;
}

/** Only the things that stop a particular gate. Used by the sign-off screen. */
export function blockersFor(validation: Validation, stage: Blocker['stops']): readonly Blocker[] {
  return validation.blockers.filter((blocker) => blocker.stops === stage);
}
