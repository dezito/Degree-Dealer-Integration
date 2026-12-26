// Chart presets of Degree Dealer (`preset:` in a chart card, the card picker and the visual editor). Checks: each preset
// expands from the sensors the entity registry finds and from its options (a series of a missing sensor is left out, a
// room needs its thermostat); each preset renders as a chart with no NaN, undefined or failed series; the visual editor's
// form lists the presets and their options; a thermostat's history is cached per entity for five minutes (a second
// regeneration does not ask Home Assistant again, and an expired entry does).
const fs = require('fs');
const vm = require('vm');
const { htmlText } = require('./html_text');
const [file] = process.argv.slice(2);
const defined = {};
class HTMLElement {
  attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; }
}
const warns = [];
const ctx = { HTMLElement, customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, log() {}, error: (...a) => warns.push(a.map(String).join(' ')), warn: (...a) => warns.push(a.map(String).join(' ')) }, Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval: () => 0, clearInterval() {}, setTimeout, clearTimeout };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx, { filename: file });
// the generators of data_generator are async functions of this realm (the cards' own AsyncFunction)
const AsyncFn = vm.runInContext('Object.getPrototypeOf(async function () {}).constructor', ctx);

const tag = (s) => `degree-dealer-${s}`;
const H = 3600000, DAY = 86400000, now = Date.now();
const d0 = new Date(now); d0.setHours(0, 0, 0, 0);
const iso = (t) => new Date(t).toISOString();
const problems = [];
const check = (ok, what) => { if (!ok) problems.push(what); console.log(`${ok ? 'ok  ' : 'FAIL'} ${what}`); };
const st = (id, state, attributes) => ({ entity_id: id, state: String(state), attributes: Object.assign({}, attributes), last_changed: iso(now), last_updated: iso(now) });
// the entity registry as the frontend has it: this integration's sensors carry their translation key
const reg = (id, key) => ({ entity_id: id, platform: 'degree_dealer', translation_key: key, unique_id: `entry_${key}`, config_entry_id: 'entry' });
const nights = [-1, 0, 1, 2].map((k) => ({ start: iso(d0.getTime() + k * DAY + 22 * H), end: iso(d0.getTime() + (k + 1) * DAY + 5.2 * H) }));
const energy_days = Array.from({ length: 30 }, (_, i) => ({ date: iso(d0.getTime() - (29 - i) * DAY).slice(0, 10), measured: 40 + 8 * Math.sin(i), predicted: 39 + 7 * Math.sin(i + 0.2) }));
const months = Array.from({ length: 24 }, (_, i) => {
  const d = new Date(d0.getFullYear(), d0.getMonth() - (23 - i), 1);
  return { month: `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`, return: 41 + Math.sin(i / 3), year_return: 40.8 + 0.1 * i, kwh: 3000 + 50 * i };
});
const states = {
  'sensor.varme_natsaenkning': st('sensor.varme_natsaenkning', '2', { unit_of_measurement: 'K', nights, mode: 'advice', window_start: nights[1].start, recovery_start: nights[1].end, missing: [] }),
  'sensor.varme_indetemperatur': st('sensor.varme_indetemperatur', '21.4', { unit_of_measurement: '°C' }),
  'sensor.varme_varmebehov': st('sensor.varme_varmebehov', '46', { unit_of_measurement: '%' }),
  'sensor.varme_fremlobsraad': st('sensor.varme_fremlobsraad', '56', { unit_of_measurement: '°C', action: 'raise', current: 53 }),
  'sensor.varme_varmetab': st('sensor.varme_varmetab', '0.31', { unit_of_measurement: 'W/K', energy_days }),
  'sensor.varme_returoverskud': st('sensor.varme_returoverskud', '1.2', { unit_of_measurement: '°C', penalty_temperature: 40, months }),
  // the plant's own sensors and a room's entities: chosen in the visual editor, found by no registry
  'sensor.udetemperatur': st('sensor.udetemperatur', '3.1', { unit_of_measurement: '°C' }),
  'sensor.fremloeb': st('sensor.fremloeb', '58', { unit_of_measurement: '°C' }),
  'sensor.retur': st('sensor.retur', '41', { unit_of_measurement: '°C' }),
  'sensor.ventil': st('sensor.ventil', '35', { unit_of_measurement: '%' }),
  'sensor.fugt': st('sensor.fugt', '44', { unit_of_measurement: '%' }),
  'climate.stue': st('climate.stue', 'heat', { current_temperature: 20.8, temperature: 21, friendly_name: 'Living room' }),
};
const entities = {
  'sensor.varme_natsaenkning': reg('sensor.varme_natsaenkning', 'night_setback'),
  'sensor.varme_indetemperatur': reg('sensor.varme_indetemperatur', 'indoor_temperature'),
  'sensor.varme_varmebehov': reg('sensor.varme_varmebehov', 'heat_demand'),
  'sensor.varme_fremlobsraad': reg('sensor.varme_fremlobsraad', 'supply_advice'),
  'sensor.varme_varmetab': reg('sensor.varme_varmetab', 'heat_loss_coefficient'),
  'sensor.varme_returoverskud': reg('sensor.varme_returoverskud', 'return_excess'),
};
// the history of a thermostat as Home Assistant's compressed websocket history gives it (attributes under `a`, time `lu`)
let historyCalls = 0;
const callWS = async (msg) => {
  if (msg.type !== 'history/history_during_period') return {};
  historyCalls++;
  const out = {};
  for (const id of msg.entity_ids || []) {
    const pts = [];
    for (let t = Date.parse(msg.start_time); t <= Date.parse(msg.end_time); t += 9e5) {
      const hr = new Date(t).getHours() + new Date(t).getMinutes() / 60;
      pts.push({ s: 'heat', lu: t / 1000, a: { current_temperature: 20.4 + Math.sin(hr / 3), temperature: hr >= 22 || hr < 5 ? 18 : 21 } });
    }
    out[id] = pts;
  }
  return out;
};
const hassWith = (st0 = states, reg0 = entities) => ({ states: st0, entities: reg0, locale: { language: 'en' }, config: { unit_system: { temperature: '°C' } }, themes: { darkMode: false }, callWS });
const hass = hassWith();
const helperKey = Object.keys(ctx).find((k) => /^__.+Cards$/.test(k));
const helper = ctx[helperKey];
const wait = () => new Promise((r) => setTimeout(r, 20));
const names = (cfg) => cfg.series.map((s) => s.name);
const ents = (cfg) => cfg.series.map((s) => s.entity);
const throwsWith = (fn, text) => { try { fn(); return false; } catch (e) { return String(e.message).includes(text); } };

(async () => {
  // 1. the expansion: each preset's series, from the registry and the options
  {
    const house = helper.expandPreset({ type: 'custom:degree-dealer-chart-card', preset: 'house' }, hass);
    check(house.graph_span === '4d' && house.header.title === 'House, 4 days', 'house: 4 days, titled');
    check(ents(house).includes('sensor.varme_natsaenkning') && ents(house).includes('sensor.varme_fremlobsraad') && ents(house).includes('sensor.varme_varmebehov') && ents(house).includes('sensor.varme_indetemperatur'), 'house: night, advice, heat demand and indoor from the registry');
    check(!ents(house).includes('sensor.udetemperatur') && !ents(house).includes('sensor.fremloeb') && !ents(house).includes('sensor.retur'), 'house: the plant sensors are not used until they are chosen');
    const withPlant = helper.expandPreset({ type: 'custom:degree-dealer-chart-card', preset: 'house', outdoor: 'sensor.udetemperatur', supply: 'sensor.fremloeb', return: 'sensor.retur' }, hass);
    check(['sensor.udetemperatur', 'sensor.fremloeb', 'sensor.retur'].every((e) => ents(withPlant).includes(e)), 'house: the chosen plant sensors are series');
    check(withPlant.series.every((s) => s.name && s.entity), 'house: every series has a name and an entity');
    const nightSeries = house.series.find((s) => s.name === 'Night');
    check(nightSeries && typeof nightSeries.data_generator === 'string' && nightSeries.data_generator.includes('nights'), 'house: the night band reads the nights attribute');
    const heat = helper.expandPreset({ type: 'custom:degree-dealer-chart-card', preset: 'heat_per_day' }, hass);
    check(heat.graph_span === '30d' && names(heat).join() === 'Measured,Predicted' && heat.series.every((s) => s.entity === 'sensor.varme_varmetab'), 'heat_per_day: measured columns and the predicted line of the heat loss sensor');
    const room = helper.expandPreset({ type: 'custom:degree-dealer-chart-card', preset: 'room', thermostat: 'climate.stue', valve: 'sensor.ventil', humidity: 'sensor.fugt' }, hass);
    check(names(room).join() === 'Temperature,Setpoint,Valve,Humidity' && room.series[0].entity === 'climate.stue', 'room: temperature, setpoint, valve and humidity');
    const roomNoValve = helper.expandPreset({ type: 'custom:degree-dealer-chart-card', preset: 'room', thermostat: 'climate.stue' }, hass);
    check(names(roomNoValve).join() === 'Temperature,Setpoint', 'room: valve and humidity are optional');
    check(throwsWith(() => helper.expandPreset({ type: 'custom:degree-dealer-chart-card', preset: 'room' }, hass), 'Choose the sensor: Thermostat'), 'room: without a thermostat the card says what to choose');
    const yr = helper.expandPreset({ type: 'custom:degree-dealer-chart-card', preset: 'year_return' }, hass);
    check(names(yr).join() === 'Return per month,Year return,Penalty limit' && yr.series.every((s) => s.entity === 'sensor.varme_returoverskud'), 'year_return: the month returns, the year return and the penalty line of the return sensor');
    // the months are °C attributes: converted in a house in °F, not in one in °C
    const hassF = Object.assign({}, hass, { config: Object.assign({}, hass.config, { unit_system: { temperature: '°F' } }) });
    const yrF = helper.expandPreset({ type: 'custom:degree-dealer-chart-card', preset: 'year_return' }, hassF);
    check(yrF.series.every((s) => s.data_generator.includes('* 1.8 + 32') && s.unit === ' °F') && yr.series.every((s) => !s.data_generator.includes('* 1.8')), 'year_return: the °C attributes in °F in a house in °F');
    // the temperature axis has no hard bounds: an outdoor temperature below 0 or a supply in °F is not cut off
    const houseAxis = helper.expandPreset({ type: 'custom:degree-dealer-chart-card', preset: 'house' }, hass).yaxis.find((a) => a.id === 'temp');
    check(houseAxis && houseAxis.min === undefined && houseAxis.max === undefined, 'house: the temperature axis is not clipped');
    // another Degree Dealer sensor as the chart entity is refused (it would give an empty chart)
    check(throwsWith(() => helper.expandPreset({ type: 'custom:degree-dealer-chart-card', preset: 'heat_per_day', entity: 'sensor.varme_natsaenkning' }, hass), 'does not fit the chart'), 'heat_per_day: the night setback sensor as its entity is refused');
    check(throwsWith(() => helper.expandPreset({ type: 'custom:degree-dealer-chart-card', preset: 'house' }, hassWith(states, {})), 'Choose a sensor for the chart'), 'no Degree Dealer sensor: the card says it needs one');
    check(throwsWith(() => helper.expandPreset({ type: 'custom:degree-dealer-chart-card', preset: 'house', entity: 'sensor.udetemperatur' }, hass), 'does not fit the chart'), 'a sensor of another integration as the chart entity is refused');
  }
  // 2. the rendering: each preset is a chart with its series drawn and no NaN, undefined or failed series
  const cases = [
    ['house', { outdoor: 'sensor.udetemperatur', supply: 'sensor.fremloeb', return: 'sensor.retur' }],
    ['heat_per_day', {}],
    ['room', { thermostat: 'climate.stue', valve: 'sensor.ventil', humidity: 'sensor.fugt' }],
    ['year_return', {}],
  ];
  for (const [preset, opts] of cases) {
    try {
      const el = new defined[tag('chart-card')]();
      el.setConfig(Object.assign({ type: `custom:${tag('chart-card')}`, preset }, opts));
      el.hass = hass;
      await wait();
      await el._regen();
      const html = el.shadowRoot.innerHTML.replace(/<style>[\s\S]*?<\/style>/, '');
      const bad = /NaN|undefined|Infinity|\[object Object\]/.exec(html);
      const failed = (el._data || []).filter((d) => d.err);
      check(!el._err && !bad && failed.length === 0 && html.includes('<svg') && htmlText(html).length > 0, `${preset}: renders (${el._err || (bad ? bad[0] : failed.map((d) => d.err).join(' | ')) || 'ok'})`);
    } catch (e) {
      check(false, `${preset}: THROW ${e.stack.split('\n').slice(0, 2).join(' | ')}`);
    }
  }
  // 3. the visual editor: the preset select lists the four presets, and the options of all of them are fields of the form
  {
    const form = await defined[tag('chart-card')].getConfigForm();
    const select = form.schema.find((s) => s.name === 'preset');
    const values = select && select.selector.select.options.map((o) => o.value);
    check(values && values.sort().join() === 'heat_per_day,house,room,year_return', 'editor: the preset select lists the four presets');
    const fields = form.schema.map((s) => s.name);
    check(['outdoor', 'supply', 'return', 'thermostat', 'valve', 'humidity', 'entity'].every((f) => fields.includes(f)), 'editor: the options of the presets are fields');
    check(form.computeLabel({ name: 'thermostat' }) === 'Thermostat' && form.computeLabel({ name: 'outdoor' }) === 'Outdoor temperature', 'editor: the labels of the options');
    let refused = false;
    try { form.assertConfig({ type: 'custom:degree-dealer-chart-card', preset: 'room', thermostat: 'climate.stue' }); } catch (e) { refused = true; }
    check(!refused, 'editor: a preset card is accepted by the form');
  }
  // 4. the history of a thermostat: one request per entity for five minutes, shared by its series
  {
    const room = helper.expandPreset({ type: 'custom:degree-dealer-chart-card', preset: 'room', thermostat: 'climate.stue' }, hass);
    const gen = (s) => new AsyncFn('entity', 'start', 'end', 'hass', s.data_generator);
    const entity = states['climate.stue'];
    const start = new Date(now - 3 * DAY), end = new Date(now);
    ctx.__ddHistory.clear(); // (the rendering above filled it)
    const hist = { before: historyCalls };
    await gen(room.series[0])(entity, start, end, hass);
    await gen(room.series[1])(entity, start, end, hass);
    check(historyCalls - hist.before === 1, `a thermostat's history is asked once for its two series (asked ${historyCalls - hist.before}x)`);
    await gen(room.series[0])(entity, new Date(start.getTime() + H), end, hass);
    check(historyCalls - hist.before === 1, 'a second regeneration within five minutes does not ask again');
    const pts = await gen(room.series[0])(entity, start, end, hass);
    check(pts.length > 0 && pts.every((p) => p[0] >= start.getTime() && p[0] <= end.getTime()), 'the cached points are cut to the window');
    ctx.__ddHistory.get('climate.stue').at -= 6 * 60 * 1000;
    await gen(room.series[0])(entity, start, end, hass);
    check(historyCalls - hist.before === 2, 'after five minutes the history is asked again');
    // a window that starts earlier than the cached one is asked again too
    await gen(room.series[0])(entity, new Date(now - 10 * DAY), end, hass);
    check(historyCalls - hist.before === 3, 'a window starting before the cached one is asked again');
  }
  console.log(problems.length ? `PROBLEMS: ${problems.length}` : 'ALL OK');
  if (problems.length) process.exitCode = 1;
})().catch((e) => { console.log(`THROW ${e.stack}`); process.exitCode = 1; });
