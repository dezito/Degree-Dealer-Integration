// The weekly plan card: shows the plan, an administrator edits a day and saves only the days changed; others only read.
const fs = require('fs');
const vm = require('vm');
const [file] = process.argv.slice(2);
const defined = {};
class HTMLElement {
  attachShadow() { this.on = {}; this.shadowRoot = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [], addEventListener: (n, f) => { this.on[n] = f; } }; return this.shadowRoot; }
}
const ctx = { HTMLElement, CustomEvent: class {}, ResizeObserver: class { observe() {} disconnect() {} }, performance: { now: () => 0 }, requestAnimationFrame: () => 0,
  customElements: { get: (t) => defined[t], define: (t, c) => { defined[t] = c; } }, console: { info() {}, log() {}, warn() {}, error() {} },
  Date, Math, Intl, Number, String, Array, Map, Set, Object, isNaN, isFinite, parseFloat, JSON, Promise, setInterval: () => 0, clearInterval: () => 0, setTimeout, addEventListener() {}, removeEventListener() {} };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(`'use strict';${fs.readFileSync(file, 'utf8')}`, ctx, { filename: file });
let bad = 0;
const check = (ok, what) => { if (!ok) bad += 1; console.log(`${ok ? 'ok  ' : 'FAIL'} ${what}`); };
const DAYS = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday'];
const plan = () => Object.fromEntries(DAYS.map((d) => [d, { night_end: '06:00', night_start: '22:00', day_temperature: 21, night_temperature: 18, away_temperature: 17, away_periods: [{ from: '20:00', to: '24:00' }] }]));
const ID = 'sensor.plan';
const make = (admin, week = plan(), callService = async () => {}) => {
  const card = new (defined['degree-dealer-weekly-plan-card'])();
  card.setConfig({ entity: ID });
  card.hass = { states: { [ID]: { state: 'day', attributes: { week } } }, user: { is_admin: admin }, locale: { language: 'da' }, callService };
  return card;
};
const click = (card, what, arg) => card.on.click({ target: { closest: () => ({ dataset: { do: what, arg } }) } });
const type = (card, key, value, index) => card.on.change({ target: { dataset: { key, index }, value } });

(async () => {
  const reader = make(false).shadowRoot.innerHTML;
  check(!reader.includes('<input') && !reader.includes('<button') && reader.includes('21° / 18° / 17°'), 'not an administrator: the plan without fields');
  check((reader.match(/class="night"/g) || []).length === 15, 'a night before and after each day, and the legend');
  check(!/undefined|NaN/.test(reader), 'no missing values');

  const calls = [];
  const card = make(true, plan(), async (...a) => { calls.push(a); });
  click(card, 'day', 'friday');
  check(card.shadowRoot.innerHTML.includes('data-do="save" disabled'), 'nothing to save yet, although midnight is written in two ways');
  type(card, 'day_temperature', '22.5');
  type(card, 'to', '00:00', '0');
  check(!card.shadowRoot.innerHTML.includes('data-do="save" disabled'), 'a change can be saved');
  await card._save();
  check(calls.length === 1 && calls[0][1] === 'set_weekly_plan' && Object.keys(calls[0][2]).join() === 'friday' && calls[0][2].friday.day_temperature === 22.5, 'only the changed day is sent');
  check(calls[0][3].entity_id === ID && calls[0][2].friday.night_start === '22:00', 'to the sensor, with the whole day');

  type(card, 'from', '23:00', '0'); type(card, 'to', '21:00', '0');
  check(card.shadowRoot.innerHTML.includes('role="alert"') && card.shadowRoot.innerHTML.includes('data-do="save" disabled'), 'a period that ends before its start is refused');
  await card._save();
  check(calls.length === 1, 'and not sent');
  click(card, 'undo');
  click(card, 'del', '0'); click(card, 'copy', 'weekend');
  check(Object.keys(card._changed()).join() === 'friday,saturday,sunday', 'copied to the weekend');
  type(card, 'night_temperature', '');
  check(card.shadowRoot.innerHTML.includes('data-do="save" disabled'), 'an empty temperature is refused');

  type(card, 'night_temperature', '35');
  check(card.shadowRoot.innerHTML.includes('data-do="save" disabled'), 'a temperature out of range is refused');
  type(card, 'night_temperature', '18');
  for (let n = 0; n < 9; n += 1) if (!card.shadowRoot.innerHTML.includes('data-do="add" disabled')) click(card, 'add');
  check(card._week().friday.away_periods.length === 6, 'at most six periods a day');

  const switched = make(true);
  const on = () => switched.shadowRoot.innerHTML.includes('data-do="away" aria-checked="true"');
  click(switched, 'day', 'monday');
  check(on() && switched.shadowRoot.innerHTML.includes('Væk hjemmefra i faste tidsrum denne dag'), 'the day has its own switch for being away');
  click(switched, 'away');
  check(!on() && switched._week().monday.away_periods.length === 0 && Object.keys(switched._changed()).join() === 'monday', 'turned off: only this day has no periods');
  click(switched, 'away');
  check(on() && !Object.keys(switched._changed()).length, 'turned on again: the periods are back');
  // copied over: the day's own old periods are gone
  click(switched, 'away'); click(switched, 'day', 'sunday'); switched._week(); click(switched, 'del', '0'); click(switched, 'copy', 'all'); click(switched, 'day', 'monday'); click(switched, 'away');
  check(switched._week().monday.away_periods.map((x) => `${x.from}-${x.to}`).join() === '08:00-15:30', 'a copied day does not get its old periods back');
  // saved without them: they are still there to turn on again
  const stored = plan(), kept = make(true, stored, async (domain, action, days) => { Object.assign(stored, days); }); click(kept, 'day', 'monday'); click(kept, 'away'); await kept._save(); click(kept, 'away');
  check(kept._week().monday.away_periods[0].from === '20:00', 'after saving the periods can be turned on again');
  click(kept, 'away'); click(kept, 'undo'); check(!Object.keys(kept._off).length, 'undo forgets them');
  const home = plan(); home.monday.away_periods = [];
  const first = make(true, home); click(first, 'day', 'monday'); click(first, 'away');
  check(first._week().monday.away_periods.map((x) => `${x.from}-${x.to}`).join() === '08:00-15:30', 'turned on the first time: working hours to change');

  const failing = make(true, plan(), async () => { throw new Error('<b>no</b>'); });
  type(failing, 'day_temperature', '20');
  await failing._save();
  check(failing.shadowRoot.innerHTML.includes('&lt;b&gt;no') && Object.keys(failing._changed()).length === 1, 'a refused plan is told and kept to try again');

  const late = plan(); late.friday.night_start = '00:30';
  const html = make(true, late); click(html, 'day', 'monday');
  check(html._bar(late, 'saturday').includes('00:30–06:00') && !html._bar(late, 'friday').includes('00:30'), 'a night from after midnight is on the next day');
  console.log(bad ? `PROBLEMS ${bad}` : 'ALL OK');
  process.exit(bad ? 1 : 0);
})();
