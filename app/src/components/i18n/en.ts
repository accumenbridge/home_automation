/**
 * The consumer shell's own string catalogue. **English is the key set.**
 *
 * WHY THIS IS NOT IN `src/i18n/en.ts`
 * ----------------------------------
 * It should be, and eventually it will be: `st()` in this folder falls through
 * to the core `t()` for every key the core catalogue already owns, so folding
 * these entries into `src/i18n/en.ts` and `src/i18n/ml.ts` is a copy-paste and
 * a delete, with no call-site change anywhere. The split exists because the
 * shell and the core catalogue are written by different hands at the same time,
 * and two people editing one object literal is how a translation gets lost.
 * Merging is a one-line change in `src/i18n/index.ts` -- spread `shellEn` into
 * `en` and `shellMl` into `ml` -- and until somebody does,
 * `__tests__/screens.test.tsx` holds this half to the same parity rules.
 *
 * The rules are the core catalogue's rules, and they are enforced by
 * `__tests__/screens.test.tsx` rather than asked for politely:
 *
 * * Every key here exists in `ml.ts` with a non-empty value and the same
 *   `{placeholders}`.
 * * No screen, component or navigation file may contain a user-visible string
 *   literal. The test greps the sources for them.
 * * There is no plural engine, so a count that reads badly at one has its own
 *   key (`home.bodies.one`) rather than an "s" glued on by code.
 *
 * A NOTE ON THE MONEY WORDING
 * ---------------------------
 * Anything derived from an ESTIMATED reading -- see `Confidence` in
 * `hub/veyviz_agent/types.py` -- is rendered through `value.estimated.suffix`,
 * which is why that key is a suffix and not a separate badge string: a rupee
 * figure and its qualifier must not be able to be laid out apart from each
 * other by a screen that forgot.
 */

export const shellEn = {
  // -------------------------------------------------------------- navigation
  'nav.home': 'Home',
  'nav.energy': 'Energy',
  'nav.rooms': 'Rooms',
  'nav.health': 'Health',
  'nav.guardian': 'Guardian',

  // ------------------------------------------------------------------ shell
  'shell.loading': 'Reading the house…',
  'shell.error': 'Could not read from the hub. {message}',
  'shell.empty': 'Nothing here yet.',
  'shell.offline.banner': 'Offline. This is the last thing the house said, and controls are off.',
  'shell.remote.banner': 'Connected through the internet. Switching may take a moment.',
  'shell.lastHeard': 'Last read {time}',

  // ------------------------------------------------------------- confidence
  'value.estimated.suffix': '{value} (estimated)',
  'value.estimated': 'Estimated',
  'value.estimated.detail':
    'Worked out from a measurement and an assumption, not measured directly.',
  'value.unknown.detail': 'The hub could not measure this. It is not zero.',
  'value.share': '{percent}% of the bill',

  // ------------------------------------------------------------------- time
  'time.minutes': '{value} min',
  'time.hoursMinutes': '{hours} h {minutes} min',
  'time.days': '{value} days',
  'time.range': '{start} to {end}',

  // ------------------------------------------------------------------- home
  'home.title': 'Home',
  'home.todayCost': 'Today so far',
  'home.todayCost.none': 'Nothing metered today yet.',
  'home.cycleCost': 'This cycle so far',
  'home.quickToggles': 'Quick switches',
  'home.quickToggles.empty': 'No quick switches set up yet.',
  'home.needsAttention': 'Needs attention',
  'home.needsAttention.none': 'Nothing needs attention.',
  'home.houseState': 'The house',
  'home.mode.home_awake': 'Home, awake',
  'home.mode.home_asleep': 'Home, asleep',
  'home.mode.away': 'Away',
  'home.mode.vacant': 'Vacant',
  'home.mode.unknown': 'The house has not said',
  'home.bodies.none': 'Nobody at home',
  'home.bodies.one': '1 person at home',
  'home.bodies.many': '{count} people at home',
  'home.armed': 'Armed',
  'home.disarmed': 'Not armed',
  'home.roomsInUse': '{count} of {total} rooms in use',
  'home.supply.grid': 'On mains',
  'home.supply.inverter': 'On the inverter',
  'home.supply.unknown': 'Supply unknown',
  'home.allOff': 'Switch everything off',

  // ----------------------------------------------------------------- energy
  'energy.title': 'Energy',
  'energy.cycle.units': '{units} units this cycle',
  'energy.cycle.day': 'Day {day} of {days}',
  'energy.cycle.monthly': 'Monthly billing',
  'energy.cycle.biMonthly': 'Two-monthly billing',
  'energy.charge.soFar': 'Energy charge so far',
  'energy.projection': 'Heading for about {units} units',
  'energy.projection.range': 'Between {low} and {high} units',
  'energy.projection.bill': 'That is about {rupees}',
  'energy.projection.withheld': 'Too early to say where this cycle is heading.',
  'energy.projection.withheld.why': '{reason}',
  'energy.boundary.next': 'Next slab boundary at {units} units',
  'energy.boundary.none': 'Already past the last slab boundary.',
  'energy.boundary.remaining': '{units} units to go',
  'energy.crossing.willCross': 'On course to cross {units} units.',
  'energy.crossing.willNotCross': 'Not on course to cross {units} units.',
  'energy.crossing.cost': 'Crossing costs {rupees}',
  'energy.crossing.explain':
    'Past {units} units, one rate applies to every unit, not just the extra ones: {before} becomes {after}.',
  'energy.crossing.rate': 'That rate is {rupees} a unit, on all {units} units.',
  'energy.omissions': 'Energy charge and duty only. {items} not included.',
  'energy.omission.fixed charge': 'Fixed charge',
  'energy.omission.fuel surcharge': 'Fuel surcharge',
  'energy.omissions.why':
    'The published sources disagree about these, so they are left out rather than guessed at. Your real bill will be higher.',
  'energy.order': 'Tariff: {ref}',
  'energy.order.unverified': 'These rates have not been checked against the gazette yet.',
  'energy.circuits': 'Where it went',
  'energy.circuits.empty': 'No circuit is metered separately yet.',
  'energy.circuits.proportional':
    'Each circuit carries its share of the one bill. There is no per-circuit rate under a slab tariff.',
  'energy.inverter.title': 'Running on the inverter',
  'energy.inverter.reason': '{reason}',
  'energy.inverter.runtime': 'About {minutes} of battery at this load',
  'energy.inverter.runtime.unknown':
    'Battery runtime unknown: nobody has told the hub the battery size.',
  'energy.inverter.overloaded': 'The load is above the inverter rating. It will trip.',
  'energy.shed.title': 'Switch off first',
  'energy.shed.gain': 'Buys about {minutes}',
  'energy.shed.after': 'About {minutes} left after this',
  'energy.shed.advisory': 'Advice only. Nothing here switches by itself.',
  'energy.shed.empty': 'Nothing worth switching off is drawing anything measurable.',

  // ------------------------------------------------------------------ rooms
  'rooms.title': 'Rooms',
  'rooms.allOff': 'Switch everything off',
  'rooms.allOff.confirm.title': 'Switch everything off?',
  'rooms.allOff.confirm.body':
    'Every light, fan and socket the app can switch goes off. The pump, the fridge and anything marked essential are left alone.',
  'rooms.allOff.confirm.ok': 'Switch off',
  'rooms.presence.occupied': 'Someone here',
  'rooms.presence.transient': 'Passing through',
  'rooms.presence.grace': 'Just left',
  'rooms.presence.empty': 'Empty',
  'rooms.presence.unknown': 'Presence unknown',
  'rooms.switches.empty': 'Nothing switchable in this room.',
  'rooms.hold.title': 'Held by the wall switch',
  'rooms.hold.remaining': 'Releases in {time}',
  'rooms.hold.untilReleased': 'Until someone releases it',
  'rooms.hold.release': 'Release',
  'rooms.hold.explain': 'While it is held, the house leaves this switch alone.',
  'rooms.ac.title': 'Air conditioner',
  'rooms.ac.feelsLike': 'Feels like {value}',
  'rooms.ac.indoor': 'Room is {value}',
  'rooms.ac.setpoint': 'Set to {value}',
  'rooms.ac.setpoint.unknown': 'The unit has not said what it is set to.',
  'rooms.ac.preferred': 'You usually pick {value} when it feels like this.',
  'rooms.ac.dry.suggestion': 'Humid rather than hot. Dry mode will feel better and cost less.',
  'rooms.ac.dry.apply': 'Switch to dry mode',
  'rooms.ac.pending': 'Waiting for the unit to answer…',
  'rooms.ac.unverified':
    'The unit never confirmed the last command. Nothing was queued; send it again if you still want it.',
  'rooms.ac.off': 'Off',
  'rooms.suggestions.title': 'Suggestions',
  'rooms.suggestions.empty': 'No suggestions. The house is still watching.',
  'rooms.suggestions.evidence': 'Seen on {days} of the last {window} days',
  'rooms.suggestions.accept': 'Yes, do that',
  'rooms.suggestions.dismiss': 'No thanks',
  'rooms.suggestions.nothingHappens': 'Nothing happens until you say yes.',

  // ----------------------------------------------------------------- health
  'health.title': 'Health',
  'health.monthly.title': 'This month',
  'health.monthly.units': '{units} units',
  'health.monthly.charge': 'Energy charge {rupees}',
  'health.monthly.previous': 'Last cycle: {units} units, {rupees}',
  'health.monthly.noHistory': 'No finished cycle to compare against yet.',
  'health.appliances.title': 'Appliances',
  'health.appliances.empty': 'No appliance is being watched yet.',
  'health.trend.normalised': 'Compared at {value}, so the weather is not the reason.',
  'health.trend.notNormalised': 'Not corrected for the weather.',
  'health.trend.notJudged': 'Not being watched yet. {reason}',
  'health.trend.steady': 'Steady',
  'health.trend.higher': '{percent}% above its own baseline',
  'health.trend.lower': '{percent}% below its own baseline',
  'health.trend.shape.trend': 'Drifting, which is usually wear.',
  'health.trend.shape.step': 'Jumped, which is usually a fault or a change in the house.',
  'health.trend.shape.steady': 'No change worth reporting.',
  'health.trend.shape.unknown': 'Not enough days to tell a drift from a jump.',
  'health.trend.cycles': '{count} cycles held',
  'health.dismiss': 'Dismiss',
  'health.dismiss.title': 'Why are you dismissing this?',
  'health.dismiss.reason.expected': 'We changed something. This is expected.',
  'health.dismiss.reason.fixed': 'Already dealt with.',
  'health.dismiss.reason.wrong': 'This reading looks wrong.',
  'health.dismiss.reason.notNow': 'Not now. Ask again later.',
  'health.dismiss.explain': 'The reason is kept, so the house can stop making the same mistake.',
  'health.threshold.title': 'Tell me about changes over',
  'health.threshold.value': '{percent}%',
  'health.threshold.explain':
    'Lower this and you hear about smaller changes, and about more of them that turn out to be nothing.',

  // --------------------------------------------------------------- guardian
  'guardian.title': 'Guardian',
  'guardian.vacant': 'Nobody home',
  'guardian.occupied': 'Somebody is home',
  'guardian.watching': 'Guardian is watching',
  'guardian.notWatching': 'Guardian is not watching. It runs when the house is empty.',
  'guardian.humidity.title': 'Humidity',
  'guardian.humidity.room': '{room} at {value}',
  'guardian.humidity.empty': 'No humidity sensor is reporting.',
  'guardian.dry.title': 'Dry cycles',
  'guardian.dry.running': 'Drying {room} now',
  'guardian.dry.entry': '{room}, {start} to {end}',
  'guardian.dry.change': '{start} down to {end}',
  'guardian.dry.empty': 'No dry cycle has run yet.',
  'guardian.visits.title': 'Caretaker visits',
  'guardian.visits.empty': 'No visit recorded.',
  'guardian.visit.open': '{who} arrived {start} and has not tapped out',
  'guardian.visit.closed': '{who}, {start} to {end}',
  'guardian.visit.duration': '{duration} inside',
  'guardian.visit.corroborated': 'A presence sensor agreed.',
  'guardian.visit.uncorroborated': 'The fob was tapped, but nothing saw anybody.',
  'guardian.visit.photos': '{count} photos',
  'guardian.visit.photo': 'Taken {time}',
  'guardian.visit.noPhotos': 'No photos.',
  'guardian.leaks.title': 'Leak sensors',
  'guardian.leaks.dry': 'All dry.',
  'guardian.leak.entry': 'Water at {sensor} in {room}, {time}',
  'guardian.leak.entry.noRoom': 'Water at {sensor}, {time}',
  'guardian.leak.mainShut': 'The main valve was shut.',
  'guardian.leak.mainOpen': 'The main valve was left open.',
  'guardian.valve.open': 'Main valve open',
  'guardian.valve.shut': 'Main valve shut',
  'guardian.valve.shutAction': 'Shut the main valve',
  'guardian.valve.openAction': 'Open the main valve',
  'guardian.valve.confirm.shut.title': 'Shut the main valve?',
  'guardian.valve.confirm.shut.body':
    'Every tap in the house stops, and the pump has nothing to draw. Nobody can open it again from inside the house.',
  'guardian.valve.confirm.open.title': 'Open the main valve?',
  'guardian.valve.confirm.open.body':
    'If the leak is still there, the water starts again. Check that somebody has looked first.',
  'guardian.valve.unavailable': 'The hub has not said which entity the main valve is.',
  'guardian.simulation.title': 'Looks lived in',
  'guardian.simulation.on': '{target} is on now',
  'guardian.simulation.off': '{target} is off',
  'guardian.simulation.plan': 'Next {start} to {end}',
  'guardian.simulation.noPlan': 'Nothing planned.',
  'guardian.simulation.learned': 'Learned from {slots} times of the week',
  'guardian.simulation.empty': 'Occupancy simulation is not set up.',
} as const;

/** Every string the shell can render. */
export type ShellKey = keyof typeof shellEn;

/** A complete shell catalogue. A partial one does not typecheck. */
export type ShellCatalogue = Readonly<Record<ShellKey, string>>;
