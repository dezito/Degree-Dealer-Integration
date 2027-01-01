// Status card of Degree Dealer: plain sensor rows (temperature, %, K) with no battery gauge, and the insight tiles for
// tonight's night setback and the supply advice. The integration's sensors are found by the entity registry (platform,
// translation key), never by entity id: a sensor with another entity id is found too, and a sensor of another integration
// with a matching id is not. Missing sensors or attributes give no tile and no error.
const fs = require('fs');
const vm = require('vm');
const [file] = process.argv.slice(2);
const defined = {};
class HTMLElement {
  attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; }
  dispatchEvent() {}
}
const errors = [];
const ctx = { HTMLElement, CustomEvent: class {}, ResizeObserver: class { observe() {} disconnect() {} }, performance: { now: () => 0 }, requestAnimationFrame: () => 0,
  customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, warn: () => {}, error: (...a) => errors.push(a.map(String).join(' ')), log() {} },
  Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval: () => 0, clearInterval: () => 0, setTimeout, addEventListener() {}, removeEventListener() {} };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx, { filename: file });

const H = 3600000, DAY = 86400000, now = Date.now();
const d0 = new Date(now); d0.setHours(0, 0, 0, 0);
const iso = (t) => new Date(t).toISOString();
const problems = [];
const check = (ok, what) => { if (!ok) problems.push(what); console.log(`${ok ? 'ok  ' : 'FAIL'} ${what}`); };
const DEMO = 'sensor.degree_dealer_demo_';
// registry entries as the frontend has them: the platform and the translation key of each sensor
const reg = (id, key, platform = 'degree_dealer') => ({ entity_id: id, platform, translation_key: key, unique_id: `entry_${key}` });
const st = (id, state, attributes) => ({ entity_id: id, state: String(state), attributes: Object.assign({}, attributes), last_changed: iso(now), last_updated: iso(now) });
const night = { start: iso(d0.getTime() + 22 * H), end: iso(d0.getTime() + DAY + 5.2 * H) };
const sensors = {
  // the entity ids of a Danish install: nothing here carries the English key
  'sensor.varme_indetemperatur': st('sensor.varme_indetemperatur', '21.4', { unit_of_measurement: '°C', device_class: 'temperature' }),
  'sensor.varme_varmebehov': st('sensor.varme_varmebehov', '46', { unit_of_measurement: '%' }),
  'sensor.varme_natsaenkning': st('sensor.varme_natsaenkning', '2', { unit_of_measurement: 'K', mode: 'advice', window_start: night.start, recovery_start: night.end, missing: [] }),
  'sensor.varme_fremlobsraad': st('sensor.varme_fremlobsraad', '56', { unit_of_measurement: '°C', action: 'raise', current: 53 }),
  'sensor.varme_fremloeb': st('sensor.varme_fremloeb', '58', { unit_of_measurement: '°C', device_class: 'temperature' }),
};
const entities = {
  'sensor.varme_indetemperatur': reg('sensor.varme_indetemperatur', 'indoor_temperature'),
  'sensor.varme_varmebehov': reg('sensor.varme_varmebehov', 'heat_demand'),
  'sensor.varme_natsaenkning': reg('sensor.varme_natsaenkning', 'night_setback'),
  'sensor.varme_fremlobsraad': reg('sensor.varme_fremlobsraad', 'supply_advice'),
  'sensor.varme_fremloeb': { entity_id: 'sensor.varme_fremloeb', platform: 'other_integration', translation_key: 'supply_temperature' },
};
const baseHass = (lang, extraStates = {}, extraEntities = {}) => ({
  states: Object.assign({}, sensors, extraStates), entities: Object.assign({}, entities, extraEntities), locale: { language: lang }, themes: { darkMode: false }, callWS: async () => ({}),
});
const render = (lang, entityIds, extraStates, extraEntities, cfg = {}) => {
  const el = new defined['degree-dealer-status-card']();
  el.setConfig(Object.assign({ entities: entityIds }, cfg));
  el.hass = baseHass(lang, extraStates, extraEntities);
  return el.shadowRoot.innerHTML;
};
// only the given states and registry entries exist (a sensor that is not there is missing, not just unlisted)
const renderOnly = (lang, entityIds, states, registry) => {
  const el = new defined['degree-dealer-status-card']();
  el.setConfig({ entities: entityIds });
  el.hass = { states, entities: registry, locale: { language: lang }, themes: { darkMode: false }, callWS: async () => ({}) };
  return el.shadowRoot.innerHTML;
};
const ROWS = ['sensor.varme_indetemperatur', 'sensor.varme_varmebehov', 'sensor.varme_natsaenkning', 'sensor.varme_fremlobsraad', 'sensor.varme_fremloeb'];

// 1. the rows and the two insight tiles, in English and Danish; no battery gauge for the percentage row
{
  const en = render('en', ROWS);
  check(/Setback 2 K from \d{2}:\d{2}, heating starts \d{2}:\d{2}/.test(en), 'en: the night setback tile (depth, start, recovery time)');
  check(en.includes('Raise to 56 °C') && en.includes('now 53 °C'), 'en: the supply advice tile (target and current)');
  check(en.includes('21.4') && en.includes('46') && en.includes('58'), 'en: the sensor rows show their values');
  check(!/class="gauge"/.test(en), 'en: no battery gauge for a percentage or a temperature');
  const da = render('da', ROWS);
  check(/Sænkning 2 K fra \d{2}:\d{2}, varmen starter \d{2}:\d{2}/.test(da), 'da: the night setback tile');
  check(da.includes('Hæv til 56 °C') && da.includes('nu 53 °C'), 'da: the supply advice tile');
  check(da.includes('I nat'), 'da: the tile name');
}
// 2. learning: what is missing is named, and no setback is claimed
{
  const html = render('en', ['sensor.varme_natsaenkning'], { 'sensor.varme_natsaenkning': st('sensor.varme_natsaenkning', '0', { unit_of_measurement: 'K', missing: ['heat_loss_coefficient', 'time_constant'] }) });
  check(html.includes('Learning: heat loss, cooling time constant') && !html.includes('No setback'), 'missing data: the real keys in plain words, no setback claimed');
  const da = render('da', ['sensor.varme_natsaenkning'], { 'sensor.varme_natsaenkning': st('sensor.varme_natsaenkning', '0', { unit_of_measurement: 'K', missing: ['comfort_temperature', 'outdoor_temperature', 'return_tariff'] }) });
  check(da.includes('Lærer: komforttemperatur, udetemperatur, returtarif'), 'da: the missing keys in Danish');
  const unknown = render('en', ['sensor.varme_natsaenkning'], { 'sensor.varme_natsaenkning': st('sensor.varme_natsaenkning', '0', { unit_of_measurement: 'K', missing: ['some_new_key'] }) });
  check(unknown.includes('Learning: some_new_key'), 'an unknown missing key falls back to the key itself');
}
// 2b. a preview (not fixed yet) says so on the tile; a test preview says test mode too
{
  const html = render('en', ['sensor.varme_natsaenkning'], { 'sensor.varme_natsaenkning': st('sensor.varme_natsaenkning', '2', { unit_of_measurement: 'K', mode: 'preview', preview_mode: 'advice', window_start: night.start, recovery_start: night.end, missing: [] }) });
  check(/Setback 2 K from/.test(html) && html.includes('preview, fixed an hour before the night') && !html.includes('test mode'), 'preview: the note that it is fixed an hour before the night');
  const da = render('da', ['sensor.varme_natsaenkning'], { 'sensor.varme_natsaenkning': st('sensor.varme_natsaenkning', '2', { unit_of_measurement: 'K', mode: 'preview', preview_mode: 'test', window_start: night.start, recovery_start: night.end, missing: [] }) });
  check(da.includes('forhåndsvisning, fastlægges en time før natten') && da.includes('testtilstand'), 'da: the preview note, and a test preview is a test');
}
// 2c. return limit control: the advice tile is labelled as the return limit, not as the supply advice
{
  const limit = { 'sensor.varme_returgraense': st('sensor.varme_returgraense', '48', { unit_of_measurement: '°C', action: 'raise', current: 45 }) };
  const regs = { 'sensor.varme_returgraense': reg('sensor.varme_returgraense', 'return_limit_advice') };
  // one installation has one control mode: this registry holds no supply advice sensor, so the return limit is the advice
  const en = renderOnly('en', ['sensor.varme_returgraense'], limit, regs);
  check(en.includes('Return limit advice') && en.includes('Raise the limit to 48 °C') && en.includes('now 45 °C') && !en.includes('Supply advice'), 'en: the return limit advice tile');
  const da = renderOnly('da', ['sensor.varme_returgraense'], limit, regs);
  check(da.includes('Råd om returgrænse') && da.includes('Hæv grænsen til 48 °C') && !da.includes('Fremløbsråd'), 'da: the return limit advice tile');
  const down = renderOnly('en', ['sensor.varme_returgraense'], { 'sensor.varme_returgraense': st('sensor.varme_returgraense', '44', { unit_of_measurement: '°C', action: 'lower', current: 46 }) }, regs);
  check(down.includes('Lower the limit to 44 °C'), 'en: a lower return limit');
}
// 2d. a tile only for a sensor that the card shows as a row: a card with other Degree Dealer rows gets no tile
{
  const other = render('en', ['sensor.varme_indetemperatur', 'sensor.varme_varmebehov']);
  check(!other.includes('Setback') && !other.includes('Raise to') && other.includes('21.4'), 'other Degree Dealer rows: no setback and no advice tile');
  const onlyAdvice = render('en', ['sensor.varme_fremlobsraad']);
  check(onlyAdvice.includes('Raise to 56 °C') && !onlyAdvice.includes('Setback'), 'the advice row alone: the advice tile, no setback tile');
  const onlySetback = render('en', ['sensor.varme_natsaenkning']);
  check(onlySetback.includes('Setback 2 K') && !onlySetback.includes('Raise to'), 'the setback row alone: the setback tile, no advice tile');
}
// 3. no setback tonight: a depth of 0
{
  const html = render('en', ['sensor.varme_natsaenkning'], { 'sensor.varme_natsaenkning': st('sensor.varme_natsaenkning', '0', { unit_of_measurement: 'K', missing: [] }) });
  check(html.includes('No setback tonight'), 'depth 0: "No setback tonight"');
}
// 4. the test mode says so on the tile
{
  const html = render('en', ['sensor.varme_natsaenkning'], { 'sensor.varme_natsaenkning': st('sensor.varme_natsaenkning', '2', { unit_of_measurement: 'K', mode: 'test', window_start: night.start, recovery_start: night.end, missing: [] }) });
  check(html.includes('test mode'), 'test mode: shown on the tile');
}
// 5. missing sensors and attributes: no tile, no error
{
  const errBefore = errors.length;
  const html = renderOnly('en', ['sensor.varme_varmebehov'], { 'sensor.varme_varmebehov': sensors['sensor.varme_varmebehov'] }, { 'sensor.varme_varmebehov': entities['sensor.varme_varmebehov'] });
  check(!html.includes('Setback') && !html.includes('Raise') && html.includes('46'), 'no night setback or advice sensor: the row only, no tile');
  const noTimes = renderOnly('en', ['sensor.varme_natsaenkning'], { 'sensor.varme_natsaenkning': st('sensor.varme_natsaenkning', '2', { unit_of_measurement: 'K' }) }, { 'sensor.varme_natsaenkning': entities['sensor.varme_natsaenkning'] });
  check(noTimes.includes('Setback 2 K from –, heating starts –'), 'missing times: a dash, not a guess');
  const bogusAdvice = renderOnly('en', ['sensor.varme_indetemperatur'], { 'sensor.varme_indetemperatur': sensors['sensor.varme_indetemperatur'], 'sensor.varme_fremlobsraad': st('sensor.varme_fremlobsraad', 'unavailable', {}) }, { 'sensor.varme_indetemperatur': entities['sensor.varme_indetemperatur'], 'sensor.varme_fremlobsraad': entities['sensor.varme_fremlobsraad'] });
  check(!bogusAdvice.includes('Raise') && !bogusAdvice.includes('Hold'), 'an unavailable advice: no tile');
  check(errors.length === errBefore, 'missing sensors give no error');
}
// 6. found by the registry, not by entity id: the entity ids above are Danish; another integration's sensor with the same key is not used
{
  const other = renderOnly('en', ['sensor.varme_indetemperatur'], {
    'sensor.varme_indetemperatur': sensors['sensor.varme_indetemperatur'],
    'sensor.other_advice': st('sensor.other_advice', '60', { unit_of_measurement: '°C', action: 'raise', current: 50 }),
  }, {
    'sensor.varme_indetemperatur': entities['sensor.varme_indetemperatur'],
    'sensor.other_advice': { entity_id: 'sensor.other_advice', platform: 'other_integration', translation_key: 'supply_advice' },
  });
  check(!other.includes('Raise to 60') && !other.includes('Raise'), 'a sensor of another integration is not an advice, whatever its key');
}
// 7. insights: false keeps the card's own rows only
{
  const html = render('en', ROWS, {}, {}, { insights: false });
  check(!html.includes('Setback 2 K') && html.includes('21.4'), 'insights: false: no tiles, the rows stay');
}
// 8. a status card with a thermostat and a window contact (no gauge, state text)
{
  const html = render('en', ['climate.degree_dealer_demo_room', 'binary_sensor.window'], {
    'climate.degree_dealer_demo_room': st('climate.degree_dealer_demo_room', 'heat', { current_temperature: 20.8, temperature: 21, friendly_name: 'Living room' }),
    'binary_sensor.window': st('binary_sensor.window', 'on', { friendly_name: 'Window', device_class: 'window' }),
  });
  check(!/class="gauge"/.test(html) && html.includes('Living room') && html.includes('Window'), 'thermostat and window contact: rows, no gauge');
  // the thermostat shows its setpoint, and the room's temperature below it
  check(html.includes('21.0<small>°C</small>') && html.includes('now 20.8 °C'), 'thermostat: setpoint and room temperature');
  const da = render('da', ['climate.degree_dealer_demo_room'], {
    'climate.degree_dealer_demo_room': st('climate.degree_dealer_demo_room', 'heat', { current_temperature: 20.8, temperature: 21.5, friendly_name: 'Stue' }),
  });
  check(da.includes('21,5<small>°C</small>') && da.includes('nu 20,8 °C'), 'da: thermostat setpoint and room temperature');
  // switched off it keeps its setpoint (Degree Dealer's own room does): the tile says off, not the setpoint
  const off = render('en', ['climate.degree_dealer_demo_room'], {
    'climate.degree_dealer_demo_room': st('climate.degree_dealer_demo_room', 'off', { current_temperature: 20.8, temperature: 21, friendly_name: 'Living room' }),
  });
  check(/class="tile off"/.test(off) && /class="v txt">off</.test(off) && !off.includes('21.0<small>') && off.includes('now 20.8 °C'), 'thermostat off: off, with the room temperature');
  // heat/cool: the range
  const range = render('en', ['climate.degree_dealer_demo_room'], {
    'climate.degree_dealer_demo_room': st('climate.degree_dealer_demo_room', 'heat_cool', { current_temperature: 20.8, temperature: null, target_temp_low: 20, target_temp_high: 24, friendly_name: 'Living room' }),
  });
  check(range.includes('20.0–24.0<small>°C</small>'), 'heat/cool thermostat: its range');
  // in °F (Home Assistant has converted the attributes): whole degrees as whole degrees
  const fEl = new defined['degree-dealer-status-card']();
  fEl.setConfig({ entities: ['climate.degree_dealer_demo_room'] });
  fEl.hass = Object.assign(baseHass('en', { 'climate.degree_dealer_demo_room': st('climate.degree_dealer_demo_room', 'heat', { current_temperature: 69.4, temperature: 70, friendly_name: 'Living room' }) }), { config: { unit_system: { temperature: '°F' } } });
  const fHtml = fEl.shadowRoot.innerHTML;
  check(fHtml.includes('70<small>°F</small>') && fHtml.includes('now 69.4 °F'), '°F: setpoint and room temperature in °F');
  const bare = render('en', ['climate.degree_dealer_demo_room'], {
    'climate.degree_dealer_demo_room': st('climate.degree_dealer_demo_room', 'heat', { temperature: 21, friendly_name: 'Living room' }),
  });
  check(bare.includes('21.0<small>°C</small>') && !/now -?\d/.test(bare), 'thermostat without a room temperature: the setpoint only');
}
// 9. the demo entities of the debug tab get the same tiles
{
  // only the demo entities exist here: the installation's own advice sensor (above) would be found first by its registry entry
  const html = renderOnly('en', ['sensor.degree_dealer_demo_night_setback', 'sensor.degree_dealer_demo_supply_advice'], {
    'sensor.degree_dealer_demo_night_setback': st('sensor.degree_dealer_demo_night_setback', '2', { unit_of_measurement: 'K', window_start: night.start, recovery_start: night.end, missing: [] }),
    'sensor.degree_dealer_demo_supply_advice': st('sensor.degree_dealer_demo_supply_advice', '56', { unit_of_measurement: '°C', action: 'lower', current: 58 }),
  }, {});
  check(html.includes('Setback 2 K') && html.includes('Lower to 56 °C'), 'demo entities: the tiles are made from their own states');
}
// 10. a button has no state: never pressed it offers the press, not "Unknown"; pressed it says when; unavailable stays so
{
  const never = render('da', ['button.degree_dealer_eksporter_debug_fil'], { 'button.degree_dealer_eksporter_debug_fil': st('button.degree_dealer_eksporter_debug_fil', 'unknown', { friendly_name: 'Eksportér debug-fil' }) });
  check(never.includes('>Tryk<') && !never.includes('Ukendt') && !never.includes('Sidst trykket'), 'a button never pressed: Tryk, not Ukendt');
  const pressed = render('en', ['button.dd_export'], { 'button.dd_export': st('button.dd_export', iso(d0.getTime() + 9 * H + 5 * 60000), { friendly_name: 'Export' }) });
  check(pressed.includes('>Press<') && pressed.includes('Last pressed ') && pressed.includes(':05'), 'a pressed button: Press, and when it was last pressed');
  const gone = render('en', ['button.dd_export'], { 'button.dd_export': st('button.dd_export', 'unavailable', { friendly_name: 'Export' }) });
  check(gone.includes('Unavailable') && !gone.includes('>Press<'), 'an unavailable button says so');
}
console.log(problems.length ? `PROBLEMS: ${problems.length}` : 'ALL OK');
if (problems.length) process.exitCode = 1;
