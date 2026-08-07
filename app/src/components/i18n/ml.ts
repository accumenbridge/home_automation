/**
 * Malayalam, for the consumer shell.
 *
 * Same two conventions as `src/i18n/ml.ts`, for the same reasons: Western
 * Arabic numerals throughout, and established loanwords left as loanwords
 * ("ഇൻവെർട്ടർ", "യൂണിറ്റ്", "ഹബ്", "സ്ലാബ്"). A household reads its KSEB bill
 * in those words; a coined equivalent would be more correct and less
 * understood.
 *
 * The one place this file is doing more than translating is the money wording.
 * "(കണക്കാക്കിയത്)" -- estimated -- is a suffix rather than a badge for the
 * same reason it is in English: a rupee figure and its qualifier must arrive at
 * the screen as one string, so that no layout can put them on opposite sides of
 * a card.
 */

import type { ShellCatalogue } from './en';

export const shellMl: ShellCatalogue = {
  // -------------------------------------------------------------- navigation
  'nav.home': 'വീട്',
  'nav.energy': 'വൈദ്യുതി',
  'nav.rooms': 'മുറികൾ',
  'nav.health': 'ആരോഗ്യം',
  'nav.guardian': 'കാവൽ',

  // ------------------------------------------------------------------ shell
  'shell.loading': 'വീട്ടിലെ വിവരം വായിക്കുന്നു…',
  'shell.error': 'ഹബ്ബിൽ നിന്ന് വായിക്കാൻ കഴിഞ്ഞില്ല. {message}',
  'shell.empty': 'ഇവിടെ ഇതുവരെ ഒന്നുമില്ല.',
  'shell.offline.banner':
    'ഓഫ്‌ലൈൻ. വീട് അവസാനം പറഞ്ഞതാണ് ഇത്; നിയന്ത്രണങ്ങൾ പ്രവർത്തിക്കില്ല.',
  'shell.remote.banner': 'ഇന്റർനെറ്റ് വഴിയാണ് ബന്ധം. സ്വിച്ച് ചെയ്യാൻ അൽപ്പം സമയമെടുക്കാം.',
  'shell.lastHeard': 'അവസാനം വായിച്ചത് {time}',

  // ------------------------------------------------------------- confidence
  'value.estimated.suffix': '{value} (കണക്കാക്കിയത്)',
  'value.estimated': 'കണക്കാക്കിയത്',
  'value.estimated.detail':
    'നേരിട്ട് അളന്നതല്ല; ഒരു അളവിൽ നിന്നും ഒരു അനുമാനത്തിൽ നിന്നും കണക്കാക്കിയതാണ്.',
  'value.unknown.detail': 'ഹബ്ബിന് ഇത് അളക്കാൻ കഴിഞ്ഞില്ല. ഇത് പൂജ്യമല്ല.',
  'value.share': 'ബില്ലിന്റെ {percent}%',

  // ------------------------------------------------------------------- time
  'time.minutes': '{value} മിനിറ്റ്',
  'time.hoursMinutes': '{hours} മണിക്കൂർ {minutes} മിനിറ്റ്',
  'time.days': '{value} ദിവസം',
  'time.range': '{start} മുതൽ {end} വരെ',

  // ------------------------------------------------------------------- home
  'home.title': 'വീട്',
  'home.todayCost': 'ഇന്ന് ഇതുവരെ',
  'home.todayCost.none': 'ഇന്ന് ഇതുവരെ അളവൊന്നും വന്നിട്ടില്ല.',
  'home.cycleCost': 'ഈ ബില്ലിംഗ് കാലയളവിൽ ഇതുവരെ',
  'home.quickToggles': 'പെട്ടെന്നുള്ള സ്വിച്ചുകൾ',
  'home.quickToggles.empty': 'പെട്ടെന്നുള്ള സ്വിച്ചുകൾ ഇതുവരെ ക്രമീകരിച്ചിട്ടില്ല.',
  'home.needsAttention': 'ശ്രദ്ധ വേണ്ടത്',
  'home.needsAttention.none': 'ശ്രദ്ധിക്കേണ്ട ഒന്നുമില്ല.',
  'home.houseState': 'വീടിന്റെ നില',
  'home.mode.home_awake': 'വീട്ടിൽ, ഉണർന്നിരിക്കുന്നു',
  'home.mode.home_asleep': 'വീട്ടിൽ, ഉറങ്ങുന്നു',
  'home.mode.away': 'പുറത്ത്',
  'home.mode.vacant': 'ആളില്ല',
  'home.mode.unknown': 'വീട് ഇതുവരെ പറഞ്ഞിട്ടില്ല',
  'home.bodies.none': 'വീട്ടിൽ ആരുമില്ല',
  'home.bodies.one': 'വീട്ടിൽ ഒരാൾ',
  'home.bodies.many': 'വീട്ടിൽ {count} പേർ',
  'home.armed': 'കാവൽ ഓണാണ്',
  'home.disarmed': 'കാവൽ ഓഫാണ്',
  'home.roomsInUse': '{total}-ൽ {count} മുറികളിൽ ആളുണ്ട്',
  'home.supply.grid': 'കെ.എസ്.ഇ.ബി വൈദ്യുതിയിൽ',
  'home.supply.inverter': 'ഇൻവെർട്ടറിൽ',
  'home.supply.unknown': 'വൈദ്യുതി എവിടെ നിന്നെന്ന് അറിയില്ല',
  'home.allOff': 'എല്ലാം ഓഫാക്കുക',

  // ----------------------------------------------------------------- energy
  'energy.title': 'വൈദ്യുതി',
  'energy.cycle.units': 'ഈ കാലയളവിൽ {units} യൂണിറ്റ്',
  'energy.cycle.day': '{days}-ൽ {day}-ാം ദിവസം',
  'energy.cycle.monthly': 'മാസബില്ലിംഗ്',
  'energy.cycle.biMonthly': 'രണ്ടു മാസത്തെ ബില്ലിംഗ്',
  'energy.charge.soFar': 'ഇതുവരെയുള്ള എനർജി ചാർജ്',
  'energy.projection': 'ഏകദേശം {units} യൂണിറ്റിലേക്കാണ് പോകുന്നത്',
  'energy.projection.range': '{low} മുതൽ {high} വരെ യൂണിറ്റ്',
  'energy.projection.bill': 'അതായത് ഏകദേശം {rupees}',
  'energy.projection.withheld': 'ഈ കാലയളവ് എവിടേക്ക് പോകുന്നെന്ന് പറയാൻ ഇപ്പോൾ നേരത്തെയാണ്.',
  'energy.projection.withheld.why': '{reason}',
  'energy.boundary.next': 'അടുത്ത സ്ലാബ് അതിർത്തി {units} യൂണിറ്റിൽ',
  'energy.boundary.none': 'അവസാന സ്ലാബ് അതിർത്തിയും കടന്നു കഴിഞ്ഞു.',
  'energy.boundary.remaining': 'ഇനി {units} യൂണിറ്റ് ബാക്കി',
  'energy.crossing.willCross': '{units} യൂണിറ്റ് കടക്കാനുള്ള വഴിയിലാണ്.',
  'energy.crossing.willNotCross': '{units} യൂണിറ്റ് കടക്കാനുള്ള വഴിയിലല്ല.',
  'energy.crossing.cost': 'കടന്നാൽ {rupees} കൂടുതൽ',
  'energy.crossing.explain':
    '{units} യൂണിറ്റ് കടന്നാൽ അധിക യൂണിറ്റിന് മാത്രമല്ല, എല്ലാ യൂണിറ്റിനും ഒരേ നിരക്കാകും: {before} എന്നത് {after} ആകും.',
  'energy.crossing.rate': 'ആ നിരക്ക് യൂണിറ്റിന് {rupees}, മുഴുവൻ {units} യൂണിറ്റിനും.',
  'energy.omissions': 'എനർജി ചാർജും ഡ്യൂട്ടിയും മാത്രം. {items} ഉൾപ്പെടുത്തിയിട്ടില്ല.',
  'energy.omission.fixed charge': 'ഫിക്സഡ് ചാർജ്',
  'energy.omission.fuel surcharge': 'ഇന്ധന സർചാർജ്',
  'energy.omissions.why':
    'ഇവയെക്കുറിച്ച് പ്രസിദ്ധീകരിച്ച രേഖകൾ പരസ്പരം യോജിക്കാത്തതിനാൽ ഊഹിക്കാതെ ഒഴിവാക്കിയിരിക്കുന്നു. യഥാർത്ഥ ബിൽ ഇതിലും കൂടുതലായിരിക്കും.',
  'energy.order': 'താരിഫ്: {ref}',
  'energy.order.unverified': 'ഈ നിരക്കുകൾ ഗസറ്റുമായി ഇതുവരെ ഒത്തുനോക്കിയിട്ടില്ല.',
  'energy.circuits': 'എവിടെ ചെലവായി',
  'energy.circuits.empty': 'ഒരു സർക്യൂട്ടും വെവ്വേറെ അളക്കുന്നില്ല.',
  'energy.circuits.proportional':
    'ഒരൊറ്റ ബില്ലിന്റെ വിഹിതമാണ് ഓരോ സർക്യൂട്ടും വഹിക്കുന്നത്. സ്ലാബ് താരിഫിൽ സർക്യൂട്ടിന് പ്രത്യേക നിരക്കില്ല.',
  'energy.inverter.title': 'ഇൻവെർട്ടറിലാണ് വീട്',
  'energy.inverter.reason': '{reason}',
  'energy.inverter.runtime': 'ഈ ലോഡിൽ ഏകദേശം {minutes} ബാറ്ററി ബാക്കി',
  'energy.inverter.runtime.unknown':
    'ബാറ്ററി എത്ര നേരം നിൽക്കുമെന്ന് അറിയില്ല: ബാറ്ററിയുടെ വലുപ്പം ആരും ഹബ്ബിനോട് പറഞ്ഞിട്ടില്ല.',
  'energy.inverter.overloaded': 'ലോഡ് ഇൻവെർട്ടറിന്റെ ശേഷിയിലും കൂടുതലാണ്. അത് ട്രിപ്പാകും.',
  'energy.shed.title': 'ആദ്യം ഓഫാക്കേണ്ടത്',
  'energy.shed.gain': 'ഏകദേശം {minutes} കൂടുതൽ കിട്ടും',
  'energy.shed.after': 'ഇതിനു ശേഷം ഏകദേശം {minutes} ബാക്കി',
  'energy.shed.advisory': 'നിർദ്ദേശം മാത്രം. ഇവിടെ ഒന്നും സ്വയം ഓഫാകില്ല.',
  'energy.shed.empty': 'ഓഫാക്കാൻ മാത്രം അളക്കാവുന്ന ലോഡ് ഒന്നും പ്രവർത്തിക്കുന്നില്ല.',

  // ------------------------------------------------------------------ rooms
  'rooms.title': 'മുറികൾ',
  'rooms.allOff': 'എല്ലാം ഓഫാക്കുക',
  'rooms.allOff.confirm.title': 'എല്ലാം ഓഫാക്കണോ?',
  'rooms.allOff.confirm.body':
    'ആപ്പിന് ഓഫാക്കാൻ കഴിയുന്ന എല്ലാ ലൈറ്റും ഫാനും പ്ലഗ്ഗും ഓഫാകും. പമ്പ്, ഫ്രിഡ്ജ്, അത്യാവശ്യമെന്ന് അടയാളപ്പെടുത്തിയവ എന്നിവ തൊടില്ല.',
  'rooms.allOff.confirm.ok': 'ഓഫാക്കുക',
  'rooms.presence.occupied': 'ആളുണ്ട്',
  'rooms.presence.transient': 'കടന്നുപോകുന്നു',
  'rooms.presence.grace': 'ഇപ്പോൾ ഇറങ്ങി',
  'rooms.presence.empty': 'ആളില്ല',
  'rooms.presence.unknown': 'ആളുണ്ടോ എന്നറിയില്ല',
  'rooms.switches.empty': 'ഈ മുറിയിൽ സ്വിച്ച് ചെയ്യാൻ ഒന്നുമില്ല.',
  'rooms.hold.title': 'ചുവരിലെ സ്വിച്ച് പിടിച്ചുവെച്ചിരിക്കുന്നു',
  'rooms.hold.remaining': '{time} കഴിഞ്ഞ് വിടും',
  'rooms.hold.untilReleased': 'ആരെങ്കിലും വിടുന്നതുവരെ',
  'rooms.hold.release': 'വിടുക',
  'rooms.hold.explain': 'പിടിച്ചുവെച്ചിരിക്കുമ്പോൾ വീട് ഈ സ്വിച്ചിൽ ഇടപെടില്ല.',
  'rooms.ac.title': 'എ.സി',
  'rooms.ac.feelsLike': 'അനുഭവപ്പെടുന്നത് {value}',
  'rooms.ac.indoor': 'മുറിയിൽ {value}',
  'rooms.ac.setpoint': '{value} ആയി വെച്ചിരിക്കുന്നു',
  'rooms.ac.setpoint.unknown': 'എത്രയാണ് വെച്ചിരിക്കുന്നതെന്ന് യൂണിറ്റ് പറഞ്ഞിട്ടില്ല.',
  'rooms.ac.preferred': 'ഇങ്ങനെ അനുഭവപ്പെടുമ്പോൾ നിങ്ങൾ സാധാരണ {value} ആണ് വെക്കാറ്.',
  'rooms.ac.dry.suggestion':
    'ചൂടല്ല, ഈർപ്പമാണ് കൂടുതൽ. ഡ്രൈ മോഡ് കൂടുതൽ സുഖവും കുറഞ്ഞ ചെലവുമാകും.',
  'rooms.ac.dry.apply': 'ഡ്രൈ മോഡിലേക്ക് മാറ്റുക',
  'rooms.ac.pending': 'യൂണിറ്റിന്റെ മറുപടിക്കായി കാത്തിരിക്കുന്നു…',
  'rooms.ac.unverified':
    'അവസാന കമാൻഡ് യൂണിറ്റ് സ്ഥിരീകരിച്ചില്ല. ഒന്നും കാത്തുവെച്ചിട്ടില്ല; വേണമെങ്കിൽ വീണ്ടും അയക്കുക.',
  'rooms.ac.off': 'ഓഫ്',
  'rooms.suggestions.title': 'നിർദ്ദേശങ്ങൾ',
  'rooms.suggestions.empty': 'നിർദ്ദേശങ്ങളില്ല. വീട് ഇപ്പോഴും നോക്കിക്കൊണ്ടിരിക്കുന്നു.',
  'rooms.suggestions.evidence': 'കഴിഞ്ഞ {window} ദിവസത്തിൽ {days} ദിവസം കണ്ടു',
  'rooms.suggestions.accept': 'ശരി, അങ്ങനെ ചെയ്യൂ',
  'rooms.suggestions.dismiss': 'വേണ്ട',
  'rooms.suggestions.nothingHappens': 'നിങ്ങൾ സമ്മതിക്കുന്നതുവരെ ഒന്നും സംഭവിക്കില്ല.',

  // ----------------------------------------------------------------- health
  'health.title': 'ആരോഗ്യം',
  'health.monthly.title': 'ഈ മാസം',
  'health.monthly.units': '{units} യൂണിറ്റ്',
  'health.monthly.charge': 'എനർജി ചാർജ് {rupees}',
  'health.monthly.previous': 'കഴിഞ്ഞ കാലയളവ്: {units} യൂണിറ്റ്, {rupees}',
  'health.monthly.noHistory': 'താരതമ്യം ചെയ്യാൻ പൂർത്തിയായ ഒരു കാലയളവ് ഇതുവരെയില്ല.',
  'health.appliances.title': 'ഉപകരണങ്ങൾ',
  'health.appliances.empty': 'ഒരു ഉപകരണവും ഇതുവരെ നിരീക്ഷണത്തിലില്ല.',
  'health.trend.normalised': '{value} എന്ന അവസ്ഥയിൽ താരതമ്യം ചെയ്തതാണ്; കാലാവസ്ഥയല്ല കാരണം.',
  'health.trend.notNormalised': 'കാലാവസ്ഥയ്ക്ക് അനുസരിച്ച് ക്രമീകരിച്ചിട്ടില്ല.',
  'health.trend.notJudged': 'ഇതുവരെ നിരീക്ഷണത്തിലില്ല. {reason}',
  'health.trend.steady': 'മാറ്റമില്ല',
  'health.trend.higher': 'സ്വന്തം അടിസ്ഥാനത്തേക്കാൾ {percent}% കൂടുതൽ',
  'health.trend.lower': 'സ്വന്തം അടിസ്ഥാനത്തേക്കാൾ {percent}% കുറവ്',
  'health.trend.shape.trend': 'പതുക്കെ മാറുന്നു; സാധാരണ തേയ്മാനമാണ്.',
  'health.trend.shape.step': 'പെട്ടെന്ന് മാറി; സാധാരണ ഒരു തകരാറോ വീട്ടിലെ മാറ്റമോ ആണ്.',
  'health.trend.shape.steady': 'പറയത്തക്ക മാറ്റമില്ല.',
  'health.trend.shape.unknown': 'പതുക്കെയോ പെട്ടെന്നോ എന്ന് പറയാൻ വേണ്ടത്ര ദിവസങ്ങളില്ല.',
  'health.trend.cycles': '{count} സൈക്കിളുകൾ സൂക്ഷിച്ചിട്ടുണ്ട്',
  'health.dismiss': 'ഒഴിവാക്കുക',
  'health.dismiss.title': 'എന്തുകൊണ്ടാണ് ഇത് ഒഴിവാക്കുന്നത്?',
  'health.dismiss.reason.expected': 'ഞങ്ങൾ എന്തോ മാറ്റി. ഇത് പ്രതീക്ഷിച്ചതാണ്.',
  'health.dismiss.reason.fixed': 'ഇത് ശരിയാക്കിക്കഴിഞ്ഞു.',
  'health.dismiss.reason.wrong': 'ഈ അളവ് തെറ്റാണെന്ന് തോന്നുന്നു.',
  'health.dismiss.reason.notNow': 'ഇപ്പോൾ വേണ്ട. പിന്നീട് ചോദിക്കൂ.',
  'health.dismiss.explain':
    'കാരണം സൂക്ഷിക്കും, അതുവഴി വീടിന് ഇതേ തെറ്റ് ആവർത്തിക്കാതിരിക്കാം.',
  'health.threshold.title': 'ഇത്രയിൽ കൂടുതൽ മാറ്റമുണ്ടെങ്കിൽ അറിയിക്കുക',
  'health.threshold.value': '{percent}%',
  'health.threshold.explain':
    'ഇത് കുറച്ചാൽ ചെറിയ മാറ്റങ്ങളും അറിയാം; ഒപ്പം ഒന്നുമല്ലാത്ത കൂടുതൽ അറിയിപ്പുകളും വരും.',

  // --------------------------------------------------------------- guardian
  'guardian.title': 'കാവൽ',
  'guardian.vacant': 'വീട്ടിൽ ആരുമില്ല',
  'guardian.occupied': 'വീട്ടിൽ ആളുണ്ട്',
  'guardian.watching': 'കാവൽ പ്രവർത്തിക്കുന്നു',
  'guardian.notWatching': 'കാവൽ ഇപ്പോൾ പ്രവർത്തിക്കുന്നില്ല. വീട് ഒഴിഞ്ഞുകിടക്കുമ്പോഴാണ് ഇത് പ്രവർത്തിക്കുക.',
  'guardian.humidity.title': 'ഈർപ്പം',
  'guardian.humidity.room': '{room}-ൽ {value}',
  'guardian.humidity.empty': 'ഈർപ്പം അളക്കുന്ന സെൻസർ ഒന്നും വിവരം നൽകുന്നില്ല.',
  'guardian.dry.title': 'ഉണക്കൽ ചക്രങ്ങൾ',
  'guardian.dry.running': '{room} ഇപ്പോൾ ഉണക്കുന്നു',
  'guardian.dry.entry': '{room}, {start} മുതൽ {end} വരെ',
  'guardian.dry.change': '{start}-ൽ നിന്ന് {end}-ലേക്ക്',
  'guardian.dry.empty': 'ഉണക്കൽ ചക്രം ഇതുവരെ നടന്നിട്ടില്ല.',
  'guardian.visits.title': 'കെയർടേക്കർ സന്ദർശനങ്ങൾ',
  'guardian.visits.empty': 'സന്ദർശനമൊന്നും രേഖപ്പെടുത്തിയിട്ടില്ല.',
  'guardian.visit.open': '{who} {start}-ന് എത്തി, ഇതുവരെ ടാപ്പ് ചെയ്ത് ഇറങ്ങിയിട്ടില്ല',
  'guardian.visit.closed': '{who}, {start} മുതൽ {end} വരെ',
  'guardian.visit.duration': '{duration} അകത്തുണ്ടായിരുന്നു',
  'guardian.visit.corroborated': 'ഒരു സെൻസറും ഇത് ശരിവെച്ചു.',
  'guardian.visit.uncorroborated': 'ഫോബ് ടാപ്പ് ചെയ്തു, പക്ഷേ ആരെയും കണ്ടില്ല.',
  'guardian.visit.photos': '{count} ഫോട്ടോകൾ',
  'guardian.visit.photo': '{time}-ന് എടുത്തത്',
  'guardian.visit.noPhotos': 'ഫോട്ടോകളില്ല.',
  'guardian.leaks.title': 'ചോർച്ച സെൻസറുകൾ',
  'guardian.leaks.dry': 'എല്ലാം ഉണങ്ങിയിരിക്കുന്നു.',
  'guardian.leak.entry': '{room}-ലെ {sensor}-ൽ വെള്ളം, {time}',
  'guardian.leak.entry.noRoom': '{sensor}-ൽ വെള്ളം, {time}',
  'guardian.leak.mainShut': 'പ്രധാന വാൽവ് അടച്ചിരുന്നു.',
  'guardian.leak.mainOpen': 'പ്രധാന വാൽവ് തുറന്നുതന്നെ കിടന്നു.',
  'guardian.valve.open': 'പ്രധാന വാൽവ് തുറന്നിരിക്കുന്നു',
  'guardian.valve.shut': 'പ്രധാന വാൽവ് അടച്ചിരിക്കുന്നു',
  'guardian.valve.shutAction': 'പ്രധാന വാൽവ് അടയ്ക്കുക',
  'guardian.valve.openAction': 'പ്രധാന വാൽവ് തുറക്കുക',
  'guardian.valve.confirm.shut.title': 'പ്രധാന വാൽവ് അടയ്ക്കണോ?',
  'guardian.valve.confirm.shut.body':
    'വീട്ടിലെ എല്ലാ ടാപ്പും നിലയ്ക്കും, പമ്പിന് വലിക്കാൻ വെള്ളവുമുണ്ടാകില്ല. വീടിനുള്ളിൽ നിന്ന് ആർക്കും ഇത് വീണ്ടും തുറക്കാനാകില്ല.',
  'guardian.valve.confirm.open.title': 'പ്രധാന വാൽവ് തുറക്കണോ?',
  'guardian.valve.confirm.open.body':
    'ചോർച്ച ഇപ്പോഴുമുണ്ടെങ്കിൽ വെള്ളം വീണ്ടും ഒഴുകും. ആരെങ്കിലും പോയി നോക്കിയെന്ന് ഉറപ്പാക്കുക.',
  'guardian.valve.unavailable': 'പ്രധാന വാൽവ് ഏത് എന്റിറ്റിയാണെന്ന് ഹബ് പറഞ്ഞിട്ടില്ല.',
  'guardian.simulation.title': 'ആളുള്ളതുപോലെ',
  'guardian.simulation.on': '{target} ഇപ്പോൾ ഓണാണ്',
  'guardian.simulation.off': '{target} ഓഫാണ്',
  'guardian.simulation.plan': 'അടുത്തത് {start} മുതൽ {end} വരെ',
  'guardian.simulation.noPlan': 'ഒന്നും ആസൂത്രണം ചെയ്തിട്ടില്ല.',
  'guardian.simulation.learned': 'ആഴ്ചയിലെ {slots} സമയങ്ങളിൽ നിന്ന് പഠിച്ചത്',
  'guardian.simulation.empty': 'ആളുള്ളതുപോലെ കാണിക്കൽ ക്രമീകരിച്ചിട്ടില്ല.',
};
