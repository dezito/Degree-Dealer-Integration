// Renders the chart cards of the generated dashboard (cards.json, written by gen_cards.py: the house over four days,
// the energy of 30 days, a room over 72 hours) through degree-dealer-chart-card, with made-up states and history. Checks: no NaN/undefined/[object Object]
// in the output, no series that failed to generate, and the series names shown. Also a chart without `preset:` (the
// only kind this integration has) and a config that is not a chart (it must be refused, not drawn).
const fs = require('fs');
const vm = require('vm');
const { htmlText } = require('./html_text');
const [file, cardsFile] = process.argv.slice(2);
const defined = {};
class HTMLElement {
  attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; }
}
const warns = [];
const ctx = { HTMLElement, customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, window: {}, console: { info() {}, log() {}, error: (...a) => warns.push(a.map(String).join(' ')), warn: (...a) => warns.push(a.map(String).join(' ')) }, Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval: () => 0, clearInterval() {}, setTimeout, clearTimeout };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx, { filename: file });

const tag = (s) => `degree-dealer-${s}`;
const H = 3600000, DAY = 86400000, now = Date.now();
const d0 = new Date(now); d0.setHours(0, 0, 0, 0);
const iso = (t) => new Date(t).toISOString();
const DEMO = 'sensor.degree_dealer_demo_';
const nights = [-1, 0, 1, 2].map((k) => ({ start: iso(d0.getTime() + k * DAY + 22 * H), end: iso(d0.getTime() + (k + 1) * DAY + 5.2 * H) }));
const energy_days = Array.from({ length: 30 }, (_, i) => ({ date: iso(d0.getTime() - (29 - i) * DAY).slice(0, 10), measured: 40 + 8 * Math.sin(i), predicted: 39 + 7 * Math.sin(i + 0.2) }));
const st = (id, state, attributes) => ({ entity_id: id, state: String(state), attributes: Object.assign({}, attributes), last_changed: iso(now), last_updated: iso(now) });
const states = {
  [`${DEMO}night_setback`]: st(`${DEMO}night_setback`, '2', { unit_of_measurement: 'K', nights, mode: 'advice', window_start: nights[1].start, recovery_start: nights[1].end, missing: [] }),
  [`${DEMO}heat_loss_coefficient`]: st(`${DEMO}heat_loss_coefficient`, '0.31', { unit_of_measurement: 'W/K', energy_days }),
  [`${DEMO}lowering_saved`]: st(`${DEMO}lowering_saved`, '412', { unit_of_measurement: 'DKK', history: energy_days.map((d) => ({ date: d.date, cost: d.measured * 0.8, cost_without: d.measured * 0.9 })) }),
  // the return by month (the year's return and the penalty temperature), 24 months back from this month
  [`${DEMO}return_excess`]: st(`${DEMO}return_excess`, '1.2', { unit_of_measurement: '°C', penalty_temperature: 40, months: Array.from({ length: 24 }, (_, i) => {
    const d = new Date(d0.getFullYear(), d0.getMonth() - (23 - i), 1), ret = 41 + 1.5 * Math.sin(i * 0.5);
    return { month: `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`, return: Math.round(ret * 10) / 10, year_return: Math.round((40.8 + 0.1 * i) * 10) / 10, kwh: 3000 + 50 * i };
  }) }),
  [`${DEMO}outdoor_temperature`]: st(`${DEMO}outdoor_temperature`, '3.1', { unit_of_measurement: '°C' }),
  [`${DEMO}indoor_temperature`]: st(`${DEMO}indoor_temperature`, '21.4', { unit_of_measurement: '°C' }),
  [`${DEMO}supply_temperature`]: st(`${DEMO}supply_temperature`, '58', { unit_of_measurement: '°C' }),
  [`${DEMO}return_temperature`]: st(`${DEMO}return_temperature`, '41', { unit_of_measurement: '°C' }),
  [`${DEMO}supply_advice`]: st(`${DEMO}supply_advice`, '56', { unit_of_measurement: '°C', action: 'raise', current: 53 }),
  [`${DEMO}heat_demand`]: st(`${DEMO}heat_demand`, '46', { unit_of_measurement: '%' }),
  [`${DEMO}valve`]: st(`${DEMO}valve`, '35', { unit_of_measurement: '%' }),
  'climate.degree_dealer_demo_room': st('climate.degree_dealer_demo_room', 'heat', { current_temperature: 20.8, temperature: 21 }),
};
// history as Home Assistant's websocket gives it (compressed): minimal points for the sensors, attributes under `a` for the climate entity
const callWS = async (msg) => {
  const out = {};
  for (const id of msg.entity_ids || []) {
    const pts = [];
    for (let t = Date.parse(msg.start_time); t <= Date.parse(msg.end_time); t += 9e5) {
      const hr = new Date(t).getHours() + new Date(t).getMinutes() / 60;
      if (/^climate\./.test(id)) pts.push({ s: 'heat', lu: t / 1000, a: { current_temperature: 20.4 + Math.sin(hr / 3), temperature: hr >= 22 || hr < 5 ? 18 : 21 } });
      else pts.push({ s: String(40 + 20 * Math.sin(hr / 4)), lu: t / 1000 });
    }
    out[id] = pts;
  }
  return out;
};
const hass = { states, entities: {}, user: { name: 'x' }, locale: { language: 'en' }, themes: { darkMode: true }, config: { time_zone: 'Europe/Copenhagen' }, callWS };
const wait = () => new Promise((r) => setTimeout(r, 20));
const helperKey = Object.keys(ctx).find((k) => /^__.+Cards$/.test(k));
const helper = ctx[helperKey];

(async () => {
  const cards = JSON.parse(fs.readFileSync(cardsFile, 'utf8'));
  let fail = 0;
  for (const [n, item] of cards.entries()) {
    const cfg = item.card;
    try {
      const el = new defined[tag('chart-card')]();
      el.setConfig(cfg);
      el.hass = hass;
      await wait();
      await el._regen();
      const html = el.shadowRoot.innerHTML.replace(/<style>[\s\S]*?<\/style>/, '');
      const text = htmlText(html);
      const bad = /NaN|undefined|Infinity|\[object Object\]/.exec(html);
      const errs = (el._data || []).filter((d) => d.err);
      const names = cfg.series.map((s) => s.name).filter(Boolean);
      const missing = names.filter((nm) => !text.includes(nm) && !(el._data || []).some((d) => d.s && d.s.name === nm));
      if (bad) { fail++; const i = html.indexOf(bad[0]); console.log(`FAIL #${n} ${item.src} → ${bad[0]}: ...${html.slice(Math.max(0, i - 120), i + 60)}`); }
      else if (errs.length) { fail++; console.log(`FAIL #${n} ${item.src}: ${errs.length} series failed: ${errs.map((d) => d.err).join(' | ').slice(0, 300)}`); }
      else if (!html.includes('<svg')) { fail++; console.log(`FAIL #${n} ${item.src}: no chart drawn`); }
      else console.log(`ok   #${n} ${item.src.slice(0, 30).padEnd(30)} ${String(html.length).padStart(7)} ch  series=${cfg.series.length} "${((cfg.header || {}).title || '')}"${missing.length ? `  (names not shown: ${missing.join(', ')})` : ''}`);
    } catch (e) { fail++; console.log(`THROW #${n} ${item.src}: ${e.stack.split('\n').slice(0, 3).join(' | ')}`); }
  }
  // a chart card without preset: is the normal case (the presets are tested in preset_test.js); a config that is not a chart is refused
  try {
    const el = new defined[tag('chart-card')]();
    el.setConfig({ graph_span: '24h', series: [{ entity: `${DEMO}heat_demand`, name: 'Varme', history: true }] });
    el.hass = hass; await wait(); await el._regen();
    const drawn = (el._data || []).some((d) => d.pts && d.pts.length > 0);
    if (!drawn || !/<path/.test(el.shadowRoot.innerHTML)) { fail++; console.log('FAIL a chart without preset draws no series'); }
    else console.log('ok   chart without preset');
  } catch (e) { fail++; console.log(`THROW chart without preset: ${e.message}`); }
  try {
    const el = new defined[tag('chart-card')]();
    let refused = false;
    try { el.setConfig({ foo: 1 }); } catch (e) { refused = true; }
    if (!refused) { fail++; console.log('FAIL a config without series was accepted'); } else console.log('ok   config without series refused');
  } catch (e) { fail++; console.log(`THROW refusal: ${e.message}`); }
  console.log(`warnings: ${warns.length}`); warns.slice(0, 8).forEach((w) => console.log('  ', w.slice(0, 200)));
  console.log(fail ? `FAILURES: ${fail}` : 'ALL OK');
  if (fail) process.exitCode = 1;
})();
