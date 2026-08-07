/**
 * Malayalam.
 *
 * Not a courtesy. Veyviz installs in Kerala houses, and the person who most
 * needs the Guardian screen -- the parent at home while the children work
 * elsewhere -- is frequently not the person who bought the phone in English.
 * An app whose failure messages are only in English fails exactly them.
 *
 * Two conventions in here, both deliberate:
 *
 * * **Numerals stay Western Arabic.** Malayalam has its own digits and nobody
 *   in Kerala reads a meter in them. `formatNumber` uses the `ml-IN` locale,
 *   which gives Indian grouping (1,00,000 rather than 100,000) with ordinary
 *   digits -- which is what a KSEB bill looks like.
 * * **Established loanwords stay loanwords.** "ഓഫ്‌ലൈൻ", "ഹബ്", "വൈഫൈ". A
 *   coined Sanskritic equivalent would be more correct and less understood,
 *   and a status word nobody recognises at a glance is worse than an English
 *   one they do.
 */

import type { Catalogue } from './en';

export const ml: Catalogue = {
  'app.name': 'Veyviz',

  // ------------------------------------------------------------- connection
  'connection.local': 'ലോക്കൽ',
  'connection.remote': 'റിമോട്ട്',
  'connection.offline': 'ഓഫ്‌ലൈൻ',
  'connection.local.detail': 'വീട്ടിലെ വൈഫൈയിൽ ഹബ്ബുമായി നേരിട്ട് ബന്ധിപ്പിച്ചിരിക്കുന്നു.',
  'connection.remote.detail': 'ഇന്റർനെറ്റ് വഴി. അൽപ്പം സാവധാനം.',
  'connection.offline.detail': 'അവസാനം അറിഞ്ഞ നിലയാണ് കാണിക്കുന്നത്. നിയന്ത്രണങ്ങൾ ഓഫാണ്.',
  'connection.offline.since': 'വീട്ടിൽ നിന്ന് അവസാനം വിവരം കിട്ടിയത് {time}-ന്.',
  'connection.searching': 'നിങ്ങളുടെ ഹബ് തിരയുന്നു…',
  'connection.reconnecting': 'വീണ്ടും ശ്രമിക്കുന്നു…',
  'connection.retryIn': '{seconds} സെക്കൻഡിനുള്ളിൽ വീണ്ടും ശ്രമിക്കും.',
  'connection.slowLocal': 'വീട്ടിലെ വൈഫൈയിലാണ്, പക്ഷേ വേഗത കുറവാണ് ({ms} ms).',
  'connection.wrongHouse': 'ആ ഹബ് മറ്റൊരു വീടിന്റേതാണ്.',

  // ---------------------------------------------------------------- control
  'control.disabled': 'ഓഫ്‌ലൈനായിരിക്കുമ്പോൾ നിയന്ത്രണങ്ങൾ പ്രവർത്തിക്കില്ല.',
  'control.sending': 'അയയ്ക്കുന്നു…',
  'control.sent': 'പൂർത്തിയായി.',
  'control.discarded':
    '{name} മാറിയില്ല. ഒന്നും അയച്ചിട്ടില്ല, പിന്നീട് അയയ്ക്കാൻ ഒന്നും കാത്തുവെച്ചിട്ടുമില്ല.',
  'control.retry': 'വീണ്ടും ശ്രമിക്കുക',

  // ----------------------------------------------------------------- errors
  'error.offline': 'വീടുമായി ബന്ധമില്ല. ഒന്നും അയച്ചിട്ടില്ല.',
  'error.not-connected': 'ബന്ധമില്ല.',
  'error.link-lost':
    'ഹബ് മറുപടി നൽകുന്നതിന് മുൻപ് ബന്ധം നഷ്ടപ്പെട്ടു. അയയ്ക്കാൻ ഒന്നും കാത്തുവെച്ചിട്ടില്ല.',
  'error.timeout': 'ഹബ് മറുപടി നൽകിയില്ല. അയയ്ക്കാൻ ഒന്നും കാത്തുവെച്ചിട്ടില്ല.',
  'error.rejected': 'ഹബ് അത് നിരസിച്ചു.',
  'error.unauthorised': 'ഈ ഫോൺ ഹബ്ബുമായി ജോടിയാക്കിയിട്ടില്ല.',
  'error.device-offline': 'ആ ഉപകരണം ബന്ധിപ്പിച്ചിട്ടില്ല. കമാൻഡ് പിന്നീടേക്ക് സൂക്ഷിച്ചിട്ടില്ല.',
  'error.no-such-entity': 'ആ ഉപകരണം ഹബ്ബിന് അറിയില്ല.',
  'error.bad-key': 'ഈ നിയന്ത്രണം തെറ്റായി ക്രമീകരിച്ചിരിക്കുന്നു.',
  'error.protocol': 'ഈ ആപ്പ് പതിപ്പിന് മനസ്സിലാകാത്ത മറുപടിയാണ് ഹബ് നൽകിയത്.',
  'error.http': 'ഹബ്ബിലേക്ക് എത്താൻ കഴിഞ്ഞില്ല.',
  'error.control-path-violation': 'തടഞ്ഞു: നിയന്ത്രണം തത്സമയ കണക്ഷനിലൂടെ മാത്രമേ പാടുള്ളൂ.',

  // ------------------------------------------------------------------ state
  'state.unknown': 'അറിയില്ല',
  'state.on': 'ഓൺ',
  'state.off': 'ഓഫ്',
  'state.stale': 'അവസാനം അറിഞ്ഞത്',
  'state.updatedAt': '{time}-ന് പുതുക്കി',
  'state.unavailable.detail': 'ഹബ്ബിന് ഇത് അളക്കാൻ കഴിഞ്ഞില്ല. ഇത് പൂജ്യമല്ല.',

  // ------------------------------------------------------------------ units
  'unit.watts': '{value} W',
  'unit.kwh': '{value} kWh',
  'unit.celsius': '{value} °C',
  'unit.percent': '{value}%',
  'unit.rupees': '₹{value}',
  'unit.litres': '{value} ലി',
  'unit.lux': '{value} lx',
  'unit.volts': '{value} V',
  'unit.amps': '{value} A',
  'unit.milliseconds': '{value} ms',

  // ----------------------------------------------------------------- alerts
  'alert.tier.safety': 'സുരക്ഷ',
  'alert.tier.financial': 'പണം',
  'alert.tier.informational': 'അറിവിനായി',
  'alert.none': 'അറിയിക്കാൻ ഒന്നുമില്ല.',

  // ------------------------------------------------------------ diagnostics
  'diagnostics.title': 'ഡയഗ്നോസ്റ്റിക്സ്',
  'diagnostics.devicesConnected': '{total}-ൽ {connected} ഉപകരണങ്ങൾ ബന്ധിപ്പിച്ചിരിക്കുന്നു',
  'diagnostics.discarded': '{count} കമാൻഡുകൾ ഉപേക്ഷിച്ചു',
  'diagnostics.latency': 'റൗണ്ട് ട്രിപ്പ് {ms} ms',
  'diagnostics.path.local': 'വീട്ടിലെ നെറ്റ്‌വർക്ക് വഴി',
  'diagnostics.path.remote': 'ക്ലൗഡ് ടണൽ വഴി',
  'diagnostics.hub': '{host} എന്ന വിലാസത്തിലെ ഹബ്',

  // ----------------------------------------------------------------- common
  'common.retry': 'വീണ്ടും ശ്രമിക്കുക',
  'common.cancel': 'റദ്ദാക്കുക',
  'common.ok': 'ശരി',
  'common.close': 'അടയ്ക്കുക',
  'common.settings': 'ക്രമീകരണങ്ങൾ',
  'common.diagnostics': 'ഡയഗ്നോസ്റ്റിക്സ്',

  // --------------------------------------------------------------- language
  'language.en': 'ഇംഗ്ലീഷ്',
  'language.ml': 'മലയാളം',
};
