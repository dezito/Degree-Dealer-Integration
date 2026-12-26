// Loading the cards file: every element is defined with the Degree Dealer prefix, the card picker gets its entries, the debug
// tab's view strategy shows the demo (switch on) or the hint (switch off), the demo view holds the integration's cards,
// the heading and markdown cards render, and the card picker's suggestion is only for this integration's sensors.
const fs = require('fs');
const vm = require('vm');
const [file] = process.argv.slice(2);
const defined = {};
class HTMLElement {
  attachShadow() { this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }; return this.shadowRoot; }
  replaceChildren() {}
  dispatchEvent() {}
}
const warns = [];
const ctx = { HTMLElement, CustomEvent: class {}, ResizeObserver: class { observe() {} disconnect() {} }, performance: { now: () => 0 }, requestAnimationFrame: () => 0,
  customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, log() {}, warn: (...a) => warns.push(a.map(String).join(' ')), error: (...a) => warns.push(a.map(String).join(' ')) },
  Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval: () => 0, clearInterval: () => 0, setTimeout, addEventListener() {}, removeEventListener() {} };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx, { filename: file });
const wait = (ms = 20) => new Promise((r) => setTimeout(r, ms));
const problems = [];
const check = (ok, what) => { if (!ok) problems.push(what); console.log(`${ok ? 'ok  ' : 'FAIL'} ${what}`); };
const DEBUG_SWITCH = 'input_boolean.dezito_show_debug_button';

(async () => {
  // 1. every element, with the prefix
  const tags = ['degree-dealer-chart-card', 'degree-dealer-template-card', 'degree-dealer-status-card', 'degree-dealer-demo-card', 'degree-dealer-effects-panel',
    'degree-dealer-heading-card', 'degree-dealer-markdown-card', 'degree-dealer-progress-card', 'll-strategy-view-degree-dealer-effects'];
  for (const t of tags) check(typeof defined[t] === 'function', `element ${t} is defined`);
  check(!Object.keys(defined).some((t) => /battmind|cjp|calendar/.test(t)), 'no element of another integration (no calendar)');

  // 2. the card picker entries
  const picker = (ctx.customCards || []).map((c) => c.type);
  for (const t of ['degree-dealer-chart-card', 'degree-dealer-status-card', 'degree-dealer-heading-card', 'degree-dealer-markdown-card']) check(picker.includes(t), `card picker lists ${t}`);
  // 3. the helper object carries the prefix and exactly the four chart presets of this integration
  const helperKey = Object.keys(ctx).find((k) => /^__.+Cards$/.test(k));
  check(!!helperKey && helperKey.startsWith('__degree-dealer'), `helper object is ${helperKey}`);
  check(helperKey && Object.keys(ctx[helperKey].presets || {}).sort().join() === 'heat_per_day,house,room,year_return', 'the four chart presets');

  // 4. the card picker's suggestion: a chart for this integration's own numeric sensor, nothing for another integration
  const chart = (ctx.customCards || []).find((c) => c.type === 'degree-dealer-chart-card');
  const regs = { 'sensor.varme_indetemperatur': { platform: 'degree_dealer', translation_key: 'indoor_temperature' }, 'sensor.other_temp': { platform: 'other' } };
  const states = { 'sensor.varme_indetemperatur': { entity_id: 'sensor.varme_indetemperatur', state: '21.4', attributes: { unit_of_measurement: '°C' } }, 'sensor.other_temp': { entity_id: 'sensor.other_temp', state: '5', attributes: { unit_of_measurement: '°C' } } };
  const sug = chart && chart.getEntitySuggestion && chart.getEntitySuggestion({ entities: regs, states }, 'sensor.varme_indetemperatur');
  check(!!sug && sug.config.type === 'custom:degree-dealer-chart-card' && sug.config.series[0].entity === 'sensor.varme_indetemperatur', 'suggestion: a chart with the sensor history');
  check(!(chart && chart.getEntitySuggestion && chart.getEntitySuggestion({ entities: regs, states }, 'sensor.other_temp')), 'no suggestion for another integration\'s sensor');

  // 5. the debug tab: the hint when its switch is off, the demo when on
  const strategy = defined['ll-strategy-view-degree-dealer-effects'];
  const off = await strategy.generate({}, { states: {}, locale: { language: 'de' } });
  check(off.sections && JSON.stringify(off).includes(DEBUG_SWITCH) && JSON.stringify(off).includes('Demodaten'), 'debug tab off: a hint in German, naming the switch');
  const on = await strategy.generate({}, { states: { [DEBUG_SWITCH]: { state: 'on' } }, locale: { language: 'en' } });
  const cards = JSON.stringify(on);
  for (const t of ['custom:degree-dealer-chart-card', 'custom:degree-dealer-status-card', 'custom:degree-dealer-heading-card', 'custom:degree-dealer-effects-panel', 'custom:degree-dealer-demo-card']) check(cards.includes(t), `debug tab on: ${t}`);
  check(on.sections && on.sections.length >= 3, 'debug tab on: sections');

  // 6. heading card: the title style and the subtitle style
  const Heading = defined['degree-dealer-heading-card'];
  const h1 = new Heading();
  h1.setConfig({ heading: 'Huset', icon: 'mdi:home', heading_style: 'title' });
  check(h1.shadowRoot.innerHTML.includes('Huset') && h1.shadowRoot.innerHTML.includes('mdi:home') && /class="hd title"/.test(h1.shadowRoot.innerHTML), 'heading: title style with an icon');
  const h2 = new Heading();
  h2.setConfig({ heading: 'Status', heading_style: 'subtitle' });
  check(/class="hd subtitle"/.test(h2.shadowRoot.innerHTML), 'heading: subtitle style');
  let refused = false; try { new Heading().setConfig({}); } catch (e) { refused = true; }
  check(refused, 'heading: a config without heading is refused');

  // 7. markdown card: with Home Assistant's card helpers it makes a markdown card with the same content; without them it does nothing
  const Markdown = defined['degree-dealer-markdown-card'];
  const md = new Markdown();
  md.setConfig({ content: '{{ states("sensor.a") }}\n\n<details><summary>Mere</summary>\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n</details>' });
  await wait();
  check(md._el === null || md._el === undefined, 'markdown without helpers: no card, no error');
  const made = [];
  ctx.loadCardHelpers = async () => ({ createCardElement: (cfg) => { made.push(cfg); return { style: { setProperty() {} }, hass: null }; } });
  const md2 = new Markdown();
  md2.setConfig({ content: 'Hej {{ 1 + 1 }}' });
  await wait();
  check(made.length === 1 && made[0].type === 'markdown' && made[0].content === 'Hej {{ 1 + 1 }}', 'markdown with helpers: a markdown card with the content');
  delete ctx.loadCardHelpers;

  // 7b. the visual editor of the chart card: the form builds, lists the presets; a chart with series is edited as YAML
  const form = await defined['degree-dealer-chart-card'].getConfigForm();
  check(Array.isArray(form.schema) && form.schema.length > 0 && typeof form.computeLabel === 'function', 'chart editor: the form builds');
  let yamlHint = false;
  try { form.assertConfig({ type: 'custom:degree-dealer-chart-card', series: [{ entity: 'sensor.x', data_generator: 'return [];' }] }); } catch (e) { yamlHint = true; }
  check(yamlHint, 'chart editor: a chart with its own series is left to the YAML editor (the form does not break)');
  const stub = defined['degree-dealer-chart-card'].getStubConfig ? defined['degree-dealer-chart-card'].getStubConfig({ states: {}, entities: {} }) : null;
  check(!!stub && Array.isArray(stub.series), 'chart editor: the stub config is a series config');
  // 8. the demo view: the integration's cards render on the debug tab (the chart cards with the demo data)
  check(JSON.stringify(on).includes('Stue') && JSON.stringify(on).includes('Energi'), 'demo view: room and energy sections');
  console.log(`warnings: ${warns.length}`); warns.slice(0, 5).forEach((w) => console.log('  ', w.slice(0, 200)));
  problems.forEach((p) => console.log(`FAIL ${p}`));
  console.log(problems.length ? `PROBLEMS: ${problems.length}` : 'ALL OK');
  process.exitCode = problems.length ? 1 : 0;
})();
