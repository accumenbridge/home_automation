/**
 * §17 — the bill of materials, derived from the survey rather than remembered.
 *
 * The paper sheet has a BOM table at the end and the honest thing about it is
 * that every line is already implied by something the surveyor measured
 * earlier. A metal DB implies an external antenna kit. Four automated ways
 * across two boards imply two switch modules. A tank with a level sensor
 * implies a JSN-SR04T *and* the cable run that was measured in §6.
 *
 * Deriving it does two things a hand-written BOM does not: it cannot forget the
 * antenna kit, and every line carries the field it came from, so a quote query
 * three weeks later ("why is there a router UPS on this?") is answered by
 * reading the line rather than by phoning the surveyor.
 */

import { requiredDinModules } from './validate';
import { summarise } from './signal';
import type { BomLine, Survey } from './types';

export function deriveBom(survey: Survey): readonly BomLine[] {
  const lines: BomLine[] = [];
  const add = (device: string, quantity: number, where: string, because: string): void => {
    if (quantity <= 0) {
      return;
    }
    lines.push({ device, quantity, where, because });
  };

  // ------------------------------------------------------ distribution board
  const meteringWanted =
    survey.header.products.includes('assure') || survey.db.switchedCircuits !== null;
  if (meteringWanted) {
    add(
      'DB module (db_module)',
      1,
      survey.db.location ?? 'the distribution board',
      'metering and DB-side switching were scoped in §2',
    );
    add(
      'Split-core CT, 100 A : 50 mA',
      1,
      survey.db.location ?? 'the distribution board',
      'one CT per metered phase on the DB module',
    );
  }
  const switched = survey.db.switchedCircuits ?? 0;
  add(
    '25 A 2-pole contactor',
    switched,
    survey.db.location ?? 'the distribution board',
    `${switched} circuit(s) marked for switching in §2.1`,
  );
  if (meteringWanted || switched > 0) {
    add(
      'Dedicated 6 A MCB for the Veyviz supply',
      1,
      survey.db.location ?? 'the distribution board',
      'the Veyviz supply gets its own way, per §2.2',
    );
  }
  const required = requiredDinModules(survey);
  const free = survey.db.freeModules;
  if (free !== null && required > free) {
    add(
      'DB extension box',
      1,
      survey.db.location ?? 'the distribution board',
      `${required} modules needed against ${free} free (§2.2 shortfall of ${required - free})`,
    );
  }
  if (survey.db.enclosure === 'metal') {
    add(
      'External antenna kit',
      1,
      survey.db.location ?? 'the distribution board',
      'the DB enclosure is metal (§2), so the node cannot use its internal antenna',
    );
  }

  // ------------------------------------------------------------ switch boards
  const boardsToAutomate = survey.boards.filter(
    (board) => (board.waysToAutomate ?? 0) > 0 || board.ways.some((way) => way.veyvizChannel !== null),
  );
  add(
    'Switch module 4-channel, L-L-L-N (switch4)',
    boardsToAutomate.length,
    boardsToAutomate.map((board) => board.room ?? board.id).join(', ') || 'switch boards',
    `${boardsToAutomate.length} board(s) with ways to automate in §8`,
  );
  const conduit = survey.boards.reduce(
    (total, board) => total + (board.neutralRunConduitM ?? 0),
    0,
  );
  const cable = survey.boards.reduce((total, board) => total + (board.neutralRunCableM ?? 0), 0);
  if (conduit > 0 || cable > 0) {
    add(
      'Conduit / cable / civil',
      1,
      'switch boards needing a neutral pulled in',
      `${conduit} m conduit and ${cable} m cable priced in §8`,
    );
  }

  // -------------------------------------------------------------- presence
  add(
    'Presence node (presence)',
    survey.rooms.length,
    survey.rooms.map((room) => room.room).join(', ') || 'rooms',
    `${survey.rooms.length} room(s) surveyed for presence in §9`,
  );

  // --------------------------------------------------------- utility / tank
  const hasTank = survey.water.overheadLitres !== null;
  const hasPump = survey.loads.pump.present === true;
  if (hasTank || hasPump) {
    add(
      'Utility node (utility)',
      1,
      survey.loads.pump.starterLocation ?? 'the pump starter',
      hasPump ? 'a pump was recorded in §5.2' : 'tank level was scoped in §6',
    );
  }
  if (hasTank) {
    const run = survey.water.cableRouteM;
    add(
      `JSN-SR04T + cable, ${run === null ? 'length TBC' : `${run} m`}`,
      1,
      'the overhead tank',
      run === null
        ? 'a tank was scoped in §6 but the cable route was not measured'
        : `§6 measured a ${run} m cable route from tank to node`,
    );
  }

  // -------------------------------------------------------------------- gate
  if (survey.gate !== null) {
    add('Gate node (gate)', 1, 'the gate pillar', 'a Gate install was scoped in §11');
  }

  // --------------------------------------------------------------------- hub
  add('Hub', 1, survey.hub.location ?? 'the hub position', 'every site has exactly one hub');

  // ---------------------------------------------------------------- network
  const weakLocations = survey.signal
    .map(summarise)
    .filter((summary) => summary.verdict === 'fail' || summary.verdict === 'marginal');
  if (weakLocations.length > 0) {
    add(
      'Mesh node / AP',
      Math.max(1, Math.ceil(weakLocations.length / 2)),
      weakLocations.map((summary) => summary.location).join(', '),
      `${weakLocations.length} location(s) below -67 dBm in the §7.1 signal survey`,
    );
  }
  if (survey.network.routerOnInverterRail === false && survey.network.routerHasOwnUps === false) {
    add(
      'Router UPS',
      1,
      survey.network.routerLocation ?? 'the router',
      'the router is not backed (§7): without it, every outage kills remote visibility',
    );
  }

  return lines;
}

/** Lines the surveyor should double-check, because a field was missing. */
export function bomGaps(survey: Survey): readonly string[] {
  const gaps: string[] = [];
  if (survey.db.freeModules === null) {
    gaps.push('§2 free DIN width is not recorded, so the extension-box line cannot be decided.');
  }
  if (survey.db.switchedCircuits === null) {
    gaps.push('§2.1 has no count of circuits to switch, so no contactors are on the list.');
  }
  if (survey.water.overheadLitres !== null && survey.water.cableRouteM === null) {
    gaps.push('§6 has a tank but no cable route length, so the sensor cable is unpriced.');
  }
  if (survey.boards.length === 0 && survey.rooms.length === 0) {
    gaps.push('Neither a switch board nor a room has been surveyed. The BOM is nearly empty.');
  }
  return gaps;
}
