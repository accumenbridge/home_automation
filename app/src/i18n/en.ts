/**
 * English. **The source of truth for the key set.**
 *
 * `MessageKey` is derived from this object, and `ml.ts` is typed as
 * `Record<MessageKey, string>` -- so adding a key here and forgetting Malayalam
 * is a compile error, not a Malayalam screen with an English word in the middle
 * of it. `__tests__/i18n.test.ts` goes further and checks that the two
 * catalogues agree on the *placeholders* in every string, because a translation
 * that drops `{name}` renders a sentence with a hole in it and nothing catches
 * it until a customer sees it.
 *
 * THE WORDING RULE FOR FAILURES
 * -----------------------------
 * Every message about a command that did not go through says two things: that
 * nothing happened, and that nothing is going to happen later. That is not
 * padding. The app genuinely discards undeliverable commands (see
 * `src/connection/commandGate.ts`), and a customer who is not told so will
 * assume it is queued -- which is precisely the belief that makes them stop
 * trusting the house when a light comes on by itself. Here, it never will; the
 * words have to earn that.
 */

export const en = {
  'app.name': 'Veyviz',

  // ------------------------------------------------------------- connection
  'connection.local': 'Local',
  'connection.remote': 'Remote',
  'connection.offline': 'Offline',
  'connection.local.detail': 'Straight to your hub on the house WiFi.',
  'connection.remote.detail': 'Through the internet. A little slower.',
  'connection.offline.detail': 'Showing the last known state. Controls are off.',
  'connection.offline.since': 'Last heard from the house at {time}.',
  'connection.searching': 'Looking for your hub…',
  'connection.reconnecting': 'Trying again…',
  'connection.retryIn': 'Trying again in {seconds}s.',
  'connection.slowLocal': 'On the house WiFi, but slow ({ms} ms).',
  'connection.wrongHouse': 'That hub belongs to a different house.',

  // ---------------------------------------------------------------- control
  'control.disabled': 'Controls are off while you are offline.',
  'control.sending': 'Sending…',
  'control.sent': 'Done.',
  'control.discarded':
    '{name} did not switch. Nothing was sent, and nothing is waiting to be sent.',
  'control.retry': 'Try again',

  // ----------------------------------------------------------------- errors
  'error.offline': 'Not connected to the house. Nothing was sent.',
  'error.not-connected': 'Not connected.',
  'error.link-lost':
    'The connection dropped before the hub answered. Nothing is waiting to be sent.',
  'error.timeout': 'The hub did not answer. Nothing is waiting to be sent.',
  'error.rejected': 'The hub refused that.',
  'error.unauthorised': 'This phone is not paired with the hub.',
  'error.device-offline': 'That device is not connected. The command was not saved for later.',
  'error.no-such-entity': 'The hub does not know that device.',
  'error.bad-key': 'This control is set up wrongly.',
  'error.protocol': 'The hub said something this version of the app does not understand.',
  'error.http': 'The hub could not be reached.',
  'error.control-path-violation': 'Blocked: control must go over the live connection.',

  // ------------------------------------------------------------------ state
  'state.unknown': 'Unknown',
  'state.on': 'On',
  'state.off': 'Off',
  'state.stale': 'Last known',
  'state.updatedAt': 'Updated {time}',
  'state.unavailable.detail': 'The hub could not measure this. It is not zero.',

  // ------------------------------------------------------------------ units
  'unit.watts': '{value} W',
  'unit.kwh': '{value} kWh',
  'unit.celsius': '{value} °C',
  'unit.percent': '{value}%',
  'unit.rupees': '₹{value}',
  'unit.litres': '{value} L',
  'unit.lux': '{value} lx',
  'unit.volts': '{value} V',
  'unit.amps': '{value} A',
  'unit.milliseconds': '{value} ms',

  // ----------------------------------------------------------------- alerts
  'alert.tier.safety': 'Safety',
  'alert.tier.financial': 'Money',
  'alert.tier.informational': 'For information',
  'alert.none': 'Nothing to report.',

  // ------------------------------------------------------------ diagnostics
  'diagnostics.title': 'Diagnostics',
  'diagnostics.devicesConnected': '{connected} of {total} devices connected',
  'diagnostics.discarded': '{count} commands discarded',
  'diagnostics.latency': 'Round trip {ms} ms',
  'diagnostics.path.local': 'Over the house network',
  'diagnostics.path.remote': 'Over the cloud tunnel',
  'diagnostics.hub': 'Hub at {host}',

  // ----------------------------------------------------------------- common
  'common.retry': 'Try again',
  'common.cancel': 'Cancel',
  'common.ok': 'OK',
  'common.close': 'Close',
  'common.settings': 'Settings',
  'common.diagnostics': 'Diagnostics',

  // --------------------------------------------------------------- language
  'language.en': 'English',
  'language.ml': 'മലയാളം',
} as const;

/** Every key in the app. Adding one here obliges every other catalogue. */
export type MessageKey = keyof typeof en;

/** A complete catalogue. Partial ones do not typecheck. */
export type Catalogue = Readonly<Record<MessageKey, string>>;
