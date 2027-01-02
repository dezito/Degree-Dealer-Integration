# Degree-Dealer-Integration agent guide

Instructions for coding agents working in this repository. Do not guess behavior
that writes to the heating controller or thermostats.

## Project scope

Degree Dealer is a Home Assistant custom integration installed through HACS. It
optimises the heating of a house with district heating, a gas boiler, a heat pump or an
older boiler that only the thermostats control: low return temperature (district heating),
no room overshoot, and setbacks only when they pay off. The design lives in `docs/design.md`.

- Integration code: `custom_components/degree_dealer/`
- Tests: `tests/`
- Documentation: `docs/` and `README.md`

## Better ideas are welcome

The project owner is not a heating engineer. If you know a better approach
(control strategy, physics, hydraulics, tariffs, sensors, safety) than what is
asked for or what `docs/design.md` describes, say so and explain why before or
alongside implementing the request. Point out assumptions that look wrong.

## Rules

- Start in shadow mode: calculate and expose recommendations before anything
  writes to hardware. Every write path must be behind an explicit switch.
- Writes to the heating controller must be rate limited and only sent when the
  value changes meaningfully; controller parameters may be stored in flash.
- Keep hardware specific code behind adapters (controller, thermostats, meter
  data) so other brands can be added later.
- Sister projects BattMind-Integration and Cable-Juice-Planner-Integration are references for
  structure (coordinator, config flow, dashboard, translations); follow their
  conventions where they fit.
- Translations (`strings.json` + `translations/{en,da,de,pl,uk,nl,sv,nb,fr,fi,es,it}.json`) and
  dashboard texts (`texts/{en,da,de,pl,uk,nl,sv,nb,fr,fi,es,it}.json`): update every language
  together and keep the keys identical.
- The dashboard's Overview and Settings pages are for ordinary people: short, in plain words (texts
  `easy_*`). Tables, detailed graphs and full explanations (`help_*`) belong on the Analysis page.
- A new option goes in one of the groups on the Settings page (`dashboard.SETTINGS_GROUPS`) and is
  explained there; its details go in the Analysis page's texts.
- The estimate of what the lower temperatures save (`savings.py`) must rather count too little than
  too much: in doubt (open window, missing data, unknown tariff) nothing is counted. Exception (user
  decision): the history may show a cautious estimate for a day that was not measured, always marked ≈.
- When the dashboard changes, check that each section's "Read more" text
  (`help_*` in `texts/`) still covers the entities and functions shown in it.
- HACS review requirements (raised for the sister projects): never write the
  user's own configuration (`automations.yaml`, `scripts.yaml`,
  `configuration.yaml`, any YAML the user edits), not even from a repair; keep
  blueprints backward compatible and raise a repair when the user must act.
  Check changes in ha-dev too and read its log for `Detected blocking call`;
  fakes of Home Assistant objects in tests must match the real data.
  Register services that replace/delete stored data or change config entries
  or options with `homeassistant.helpers.service.async_register_admin_service`
  and test that a read-only user gets `Unauthorized`. When the README gets
  install steps, lead with searching for Degree Dealer in HACS and keep
  "custom repository" as a fallback.
- Home Assistant quality scale: follow the
  [rules](https://contributors.home-assistant.io/core/quality-scale/rules/)
  where they fit. In place: `PARALLEL_UPDATES = 0` in every platform,
  `diagnostics.py` (area ids and names become `room_<n>` everywhere). For new
  actions: register them in `async_setup`, raise errors with
  `translation_domain`/`translation_key` from the `exceptions` section of
  `strings.json` in every language. Still missing before a HACS submission:
  `custom_components/degree_dealer/brand/icon.png` (until it exists,
  `.github/workflows/validate.yml` passes `ignore: brands` to the HACS action;
  remove that line when the icon is added) and README install and removal
  sections. `validate.yml` runs hassfest and the HACS action.
- Releases: `hacs.json` does not use `zip_release` yet, so HACS installs the
  tagged source and Home Assistant shows the `version` in `manifest.json`: set it
  before tagging. `.github/workflows/release.yml` still builds `degree_dealer.zip`
  from `custom_components/degree_dealer/` (files at the zip root) when a release is
  published; run it by hand with a tag for a release that lacks the zip. It
  sets `manifest.json` `version` in the zip from the tag (`v0.1.0` -> `0.1.0`)
  after `.github/check_version.py` has rejected versions Home Assistant won't
  load. Same workflow as the sister projects; keep them in sync. All workflows pin
  actions to a commit hash (Dependabot, `.github/dependabot.yml`, bumps them) and
  grant write permission only on the job that needs it, never on the workflow.
  When Degree Dealer shows up in
  `https://analytics.home-assistant.io/custom_integrations.json`, add the
  Installations badge to the README like the sister projects.
- Learning must go through `coordinator.snapshot()` + `coordinator.learn()`, so the
  history replay (history.py) and the live updates learn the same way.
- Replay and sampling step in real time: step in UTC and convert back with `as_local`. Never add a timedelta to a local
  time to step through a day.
- Control modes: `return` (directly connected district heating, only a return limit
  can be set; default), `supply` (mixing loop, heat exchanger, boiler, heat pump) and
  `none`. Advice logic is in `model.advise_return_limit` / `model.advise_supply`.
- Return tariff: it is settled on the year's volume-weighted return and read from
  Dansk Fjernvarme's *Motivation tariff* sensor (`meters.return_tariff`). When the
  tariff is unusable, stale (the newest meter day is older than three days) or not
  based on the year's return, the whole rise is charged at the higher of the fixed
  rate and the last tariff read; with neither, no setback is advised. Missing data
  must never make a setback cheaper.
- Rooms are Home Assistant areas. `discovery.py` pre-fills each room with the
  area's thermostats, temperature, valve, window/door, motion and humidity
  entities; the user can adjust them in the flow.
- The weekly plan is the integration's own (`weekly.py`, `const.WEEK_KEYS`), never a schedule
  helper; rooms only have an offset. The night times, the plan's temperatures and the control
  options are set on the dashboard or by entities, not in the config flow. In night mode `plan`
  the depth follows the plan's night temperature, still limited to 1 K until the heat-up rate is
  learnt, by cold mornings, and to none without the night's outdoor temperature.
- Night setback: Degree Dealer publishes tonight's depth and `recovery_start`. With the
  *Control thermostats* switch on (off by default, admin only) `controller/` applies
  them; otherwise the user's own automation does. The learning must see the room's target,
  never the thermostat's setpoint with the regulation's offset. Options that are also
  entities stay in the entry's options (`const.LIVE_KEYS`). The night plan
  is fixed only in the hour before the night starts and kept until the night ends.
  The economics use the same recovery start as the published `recovery_start`
  (`model.recovery_offset`). Comfort is judged only for nights whose recovery
  started at the plan's time. The heat-up rate and the heating's dead time are the
  house's, learnt from the last nights' recoveries (`nights.learnt_heat_up`: at least
  three of the last five within 30 days); tonight's rate follows the night's outdoor
  temperature (`nights.heat_up_rate_at`), faster only within the outdoor temperatures
  measured. While it is not learnt, the setback is capped at 1 K and comfort is
  not judged. The comfort temperature is learnt only from setpoints unchanged for
  three hours. The lowest room temperature of the setback is raised so that, in every
  room with a humidity sensor and a thermostat, the day's mean humidity at the
  coldest surface with the night in it stays at most 80 % and the night at most
  90 % (`coordinator._mould_limit`); without the night's outdoor temperature
  there is no setback below comfort.
  The setback cools the house with the single time constant until the model
  check shows, on at least three checked nights that told the two apart, that
  the two stages of cooling predicted the drop better and the degree hours at
  least as well (`nights.model_check` → `two_stage.better`); with two stages only
  the slow stage's degree hours are a saving. A model that predicts a more
  profitable setback must never be used without measured nights.
  With *Control thermostats* on and *Preheat* off (user decision) the night heats up after its end:
  `recovery_start` is the night's end and the setback lasts until `warm_at` (at most `HEAT_AFTER_MAX_HOURS`,
  8 h, or the weekly plan's next change: `heat_cut`, not judged). The economics count its saving only until
  sunrise; a window after the end leaves the morning `unjudged`, never the night invalid; those nights are
  learnt apart (`coordinator._heat_after`). With Preheat on or the control off the house is warm by the night's end.
- The heat loss coefficient is the one of the fit with the sun (`model.fit_heat_loss_sun`)
  only once `model.energy_check` shows it predicted the meter's recent days better than the
  fit without the sun (`energy_check.sun.better`); a fit that makes a setback pay more must
  never be used without measured days.
- Extra heat sources (`heat_source.py`, `heater_control.py`): one per room, off by default, and off whenever something is
  not known. Every way out switches them off, also a failed update. Whether one is on goes by `switched_on` (a heat pump
  waiting at its setpoint is on), never by `heater_running` (heat now, for the learning). One the user switched on is never
  taken over. Predicted prices and prices in another currency are never used, and a saving that is not measured or known is
  not counted. The room's target is not changed while one runs, only the setpoint sent (`RoomControl.backup`).
- Valves set directly (`valves.py`): off by default per room. Every way out gives the valve the opening it had, also a failed
  update and a fault in the room, and takes the margin off the thermostat's setpoint. That opening is forgotten only once the
  valve shows it, is gone, or is set by something else.
- The heating plant (`plant_control.py`: the return limit or supply reference, and a boiler's relay): each behind its own
  switch, off by default. Every way out gives the owner's value back, also when the entity is slow or unavailable, and what
  was set by hand is never overwritten.
- Heat sources: `const.source_options` is the only place that hides what a source does not have; the stored options stay.
  Only district heating has a return tariff and a return limit. The heat per unit on the meter is never guessed: unset it is
  1, and a fuel meter is not read. Choosing another source clears it and the fuel price.
- `battmind.hold_battery` (`config_entry_id`, `minutes`, `source`, answer `held`) is a contract with BattMind: change both.
- A window contact that does not answer keeps its last state for `OPENING_KEEP`; one with no state at all is closed. The room is
  then held at its lowest temperature (`ThermostatState.held`), not at frost.
- A room's presence uses the house's rule (`control.presence_state`). A room that is away must not lower the comfort
  temperature the night sets back from.
- Learnt absences (`returns.py`) are off by default, never logged, recorded or in diagnostics, and deleted when switched off.
  A preheat for a guessed return starts no extra heat source, holds back `hold_temperature`, and lets the plant control
  lower nothing.
- House-wide problems (`no_heat`, `uses_more`) have `area_id` and `room` None and raise no repair.
- Cold snap (off by default) limits the night and the away periods, never a holiday; no early stop runs meanwhile.
- `comfort.py` only measures: nothing may be controlled by it.
- Do not add telemetry, undisclosed external services, credentials, or undocumented network endpoints.

## AI tools (Home Assistant LLM API)

`llm_tools.py` (read-only), `llm_control.py` (changes) and `llm_state.py`; what the user is told is in `docs/ai-tools.md`.

- Two APIs: `degree_dealer` is read-only and must never get a write path; `degree_dealer_control` may make a few listed changes.
- Register both first in entry setup and keep them over unload, reload and failed setup. Remove them only with the last
  entry: an agent with an unregistered API fails completely.
- Every change needs a preview and a single-use code bound to action, values, target, user and agent. If the state
  changed, give a new preview.
- Write in the entry's own task, shielded from cancellation, and read back before saying it changed. Undo only our own
  values.
- Check control permission on the matching dashboard entities. Codes and the change log stay in memory.
- Missing or stale data is reported as such, never as a current value. Keep the AI docs page in step with the tools.
- The tools never tell directly whether anyone is home: no presence, no learnt absences, and never the reason `nobody_home`.
  What the answers can still show indirectly is stated in the docs.

## Dashboard cards (bundled frontend)

- The cards ship in `custom_components/degree_dealer/frontend/degree-dealer-cards.js` (one file, no
  build step), served by `cards.py` with `hass.http.async_register_static_paths` and
  `frontend.add_extra_js_url` (the url carries a hash of the content), registered once per Home
  Assistant and removed when the last entry unloads. Never write Lovelace resources and never
  publish the cards as a separate HACS card. The cards load also without the dashboard option.
- The file follows BattMind's cards: general code between `/* ---- general ---- */` and
  `/* ---- end general ---- */` (no integration name in it; `tests/test_frontend_cards.py`),
  Degree Dealer's part (`SPEC`, prefix `degree-dealer`, status card insights, debug demo) in the
  integration region. In-card texts are tables for all 12 dashboard languages with the same keys.
- The generated dashboard uses only `custom:degree-dealer-heading-card` (`heading_style: title` for
  a section, `subtitle` within it), `-markdown-card`, `-status-card`, `-chart-card` and `-weekly-plan-card`. No
  third-party cards, no `card_mod`. The debug tab (`custom:degree-dealer-effects`) is added only
  while `input_boolean.dezito_show_debug_button` exists; its texts may be Danish only.
- Chart series: an entity series needs `history: true`, a name and a unit (the builder passes
  Home Assistant's temperature unit). `attribute` with history is not supported: a thermostat
  attribute's history comes from a `data_generator` reading Home Assistant's compressed websocket
  history (attributes under `a`, time `lu`, else `lc`).
- Card-picker presets (`house`, `heat_per_day`, `room`, `year_return`) are hand-written in the
  integration region; their Degree Dealer sensors are found through the entity registry
  (`SPEC.anchorOf`, translation keys), never by entity id, and the plant's and rooms' entities are
  editor options.
- A user's saved copy is never rewritten: `dashboard_repair.py` raises a repair while it has no
  `custom:degree-dealer-` card, re-checked on save, cleared by a reset, the dashboard option off or
  removing the entry.
- JS tests: `tests/frontend/` via `tests/test_frontend_js.py` (Node, or `CARDS_JS_RUNTIME`;
  `tests/frontend/run_tests.ps1` uses VS Code's Electron without Node). `tests/frontend/cards.json`
  is generated from the dashboard builder by `tests/frontend/gen_cards.py`; regenerate it after
  changing a chart (`tests/test_dashboard.py` checks it).

## Code map

```text
custom_components/degree_dealer/
├── __init__.py      Entry setup/unload, stored learning removed with the entry
├── config_flow.py   Thin file Home Assistant and hassfest require; the flows are in flow/
├── flow/            config.py, options.py, pages.py (the pages both share), schema.py: plant, rooms (areas), one page per room, meter, economy, dashboard; editing an entry
│                    opens a menu with one choice per page (or all of them)
├── dashboard/       Generated sidebar dashboard (Degree Dealer's own cards), editable in the UI: charts.py,
│                    views.py (the three pages), setup.py (texts, registration, reset)
├── dashboard_repair.py  Repair for a saved dashboard copy that still has the old built-in cards
├── cards.py         Serves frontend/degree-dealer-cards.js (static path + extra JS url)
├── frontend/        degree-dealer-cards.js: the bundled cards (heading, markdown, status, chart)
├── texts/           Dashboard texts per language ([[key]] in the templates)
├── discovery.py     Finds the usable entities of an area
├── coordinator/     coordinator.py (the class), models.py (snapshot and published data), data.py, night_plan.py,
│                    savings.py, problems.py (repairs): snapshot() reads states (live or history), learn() feeds learning,
│                    calculate() builds the data every 5 min
├── history.py       First start / button: statistics + replay of recorded states
├── control.py       Pure logic of the thermostat control: targets, heat-up in steps, regulation, what is written
├── controller/      Thermostat control: reads, writes and stores (behind the Control thermostats switch):
│                    controller.py (the class), rooms.py, presence.py, commands.py (what the user asks for), issues.py
├── weekly.py        Pure logic of the house's weekly plan: what it gives now and next, preheat and early stop
├── outlook.py       Pure logic: the plan for the next 3 days shown on the Overview, by the control's own rules
├── automation.py    Pure logic of the control's options: summer stop, way home, valve exercise
├── heat_source.py   Pure logic of an extra heat source: prices, when it runs, what it has saved
├── heater_control.py  Runs the extra heat sources: prices, calls, BattMind's battery hold, repair
├── valves.py        Sets the rooms' valves directly: the opening, whether the valve keeps it, giving it back
├── plant_control.py  Writes the return limit or supply reference and runs a boiler's relay, giving both back
├── cold.py          Pure logic: whether a cold spell is on
├── openings.py      A window contact's last state while it does not answer
├── open_window.py   Pure logic: when an open window only costs heat; informs only, never controls
├── returns.py       Pure logic: the usual return, learnt from past absences
├── comfort.py       Pure logic, measurement only: time each room held its target, check of 1/3/6 h predictions
├── notifier.py      Messages about faults and the weekly report
├── services.yaml    The actions set_weekly_plan and hold_temperature (registered in __init__.async_setup)
├── climate.py       One climate entity per controlled room: its target
├── number.py        Rooms' offset, the weekly plan's temperatures per weekday, settings with a value
├── select.py        House mode, settings that are a choice
├── datetime.py      The holiday's end
├── time.py          When the night starts and ends, per weekday
├── button.py        Learn from history, export debug file, reset dashboard (drops the edits made in the UI)
├── llm_tools.py     The read-only AI API and its tools
├── llm_control.py   The AI API that may make changes: holiday and boost, each with a preview and a code
├── llm_state.py     The AI codes, change log and hourly limit, in memory only
├── debug_export.py  The debug file: diagnostics and 3 days of history, room names replaced, for administrators
├── entity.py        Base entity (device, translation key)
├── learning/        room.py, house.py: stored learning: daily records, time constant, room heat-up rates
├── meters.py        Dansk Fjernvarme: daily energy statistic, motivation tariff, per-day sensors
├── model/           Pure maths (heat_loss.py, advice.py, setback.py, forecast.py): heat loss fit, supply advice, setback economics
├── health.py        Pure logic: faults (radiators, valves, slower heating), extra heat, airing, schedule hints, why learning waits
├── mould.py         Pure maths: humidity at the coldest surface, mould risk, lowest temperature without mould
├── savings.py       Pure logic: what the lower temperatures save, and the cost without them
├── suggestions.py   Pure logic: suggestions shown only when the data shows them (a degree lower in the day, a room too warm with its valve closed, sensors that disagree)
├── earlier.py       Pure logic: the night setback the thermostats had before Degree Dealer, and what it saved
├── solar.py         Pure maths: the sun's elevation, the sunshine from the cloud cover or a solar power or irradiance sensor
├── nights/          records.py, heat_up.py, plan.py: night records and the night plan: test depths, cap, recovery start,
│                    house heat-up rate
├── sensor.py        The published sensors
└── switch.py        Control thermostats, room regulation, the rooms' settings, Try setbacks (test nights at 1, 2 and 3 K,
                     step by step up, off by itself once nothing is left to try)
```

## File layout

- Split a Python file of more than about 500 lines when it has a natural boundary; leave it whole when it holds one subject.
- When a change takes a Python file (tests included) past about 500 lines, suggest a split to the user: name the new files and
  what goes in each. Do not split it before the user agrees. If it holds one subject and should stay whole, say that instead.
- A split `x.py` becomes the package `x/` whose `__init__.py` re-exports the names used elsewhere, so the import path stays.
  A large class is split into mixins; the class itself is in the module named after the package.
- Use the same file names as BattMind and Cable Juice Planner for the same responsibility.
- `config_flow.py` stays a real file (hassfest requires it), and a coordinator class is in `coordinator/coordinator.py`.
- Patch a name in a test in the module that looks it up, never on the package: a patch on a re-export does nothing.

## Tests

Use the shared Windows test venv from `../ha-dev` (same pins as BattMind):

```powershell
.\ha-dev\run_tests_windows.ps1 degree
```

Home Assistant version for tests (user decision): tests always run against the
newest released Home Assistant Core, not the production installation's version
and not the `hacs.json` minimum (that minimum is a separate decision).
`requirements_test.txt` pins `pytest-homeassistant` (the test package Home
Assistant publishes from core; its version equals the Core version, e.g.
`pytest-homeassistant==2026.12.0`) and `home-assistant-frontend` to the exact
version that Core release pins (`homeassistant/components/frontend/manifest.json`
at the release tag). The old `pytest-homeassistant-custom-component` is no
longer maintained; do not use it. When a newer Core release exists, bump both
pins in Cable Juice Planner, BattMind and Degree Dealer together (they share the
`ha-dev` test venv), run each full suite once, and fix or report what fails. If
you notice the pins lag the newest release, say so and propose the bump.

Keep test runs short (user decision). While fixing, run only the test files
that cover the change (`'-n' '0'` for a single file); after a failure rerun
only what failed (`--lf`, `-x` to stop at the first failure). Run the full
suite once, after the last change and before reporting the task done: not
after every fix or review round, and in a multi-agent task only once, by the
main agent, not by each subagent. `--durations=25` shows the slowest tests.

`.github/workflows/tests.yml` runs `python -m pytest -q` from `requirements_test.txt`
on every push and pull request. That file also pins `habluetooth` (the plugin's
autouse fixture needs the version its `bluetooth` extra pins); keep it in step with
the `pytest-homeassistant` pin, as in the sister projects. The local test venv is
built from the BattMind and Cable Juice Planner requirements, so a missing pin in
this file only shows up in CI.

Ruff runs in CI for errors only (`F` and `E9`, pinned version). Don't introduce a formatter, more rules or
automatic rewrites; follow the existing style.

Before finishing a change, after the last edit, run it as CI does
(`.github/workflows/lint.yml`), from the repository root with the shared test
venv's Python: `python -m ruff check --select F,E9 --target-version py314 .`
Do not use `--fix`. `python -m ruff --version` must match the version the
workflow pins; if Ruff is missing or differs, say so and do not report the
check as passed.

## Lessons learned

When a command or approach fails because of something specific to this repository and you find out why, add one short line here (problem -> solution) so it does not happen again. This file is public: no secrets, personal data, local paths or host details. Ask first if you are unsure. Workspace and tooling lessons belong in the workspace root AGENTS.md, not here.
