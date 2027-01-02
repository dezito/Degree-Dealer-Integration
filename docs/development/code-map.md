# Code map

For contributors and coding agents. Linked from `AGENTS.md`.

```text
custom_components/degree_dealer/  The HA integration (HACS payload)
├── __init__.py                   Entry setup/unload, the actions of services.yaml, stored learning removed with the entry
├── const.py                      Constants, option defaults, and the heat price and presence helpers that read the options
├── config_flow.py                Thin file Home Assistant and hassfest require; the flows are in flow/
├── flow/                         Config and options flow: plant, rooms (areas), one page per room, meter, economy, dashboard; editing an entry opens a menu with one choice per page (or all of them)
│   ├── config.py / options.py    The config flow and the options flow
│   ├── pages.py                  The pages both share
│   └── schema.py                 Selectors, the fields of each control mode, validation
├── coordinator/                  Reads the entities, learns the house and calculates the advice every 5 min: snapshot() reads states (live or history), learn() feeds learning, calculate() builds the data
│   ├── coordinator.py            The class: storage, the update, the replay of the history, the calculation
│   ├── models.py                 What is read (`Snapshot`, `RoomReading`) and the data published (`DegreeDealerData`, `RoomStatus`)
│   ├── data.py                   snapshot() and learn(): the entities, the meter's statistic and the weather forecast
│   ├── night_plan.py             Plans the nights: setback depth, when it heats up, the later nights and the test nights
│   ├── savings.py                The return tariff, the year's costs and projection, what the lower temperatures save
│   └── problems.py               The problems on the dashboard; the repairs of the thermostats and the house's sensors
├── controller/                   Thermostat control: reads, writes and stores (behind the Control thermostats switch)
│   ├── controller.py             The class: storage, start and stop, the update, the plan for the next days
│   ├── rooms.py                  Which rooms are controlled, their target and what each thermostat gets
│   ├── presence.py               Who is home: presence, holiday, days off and the learnt return
│   ├── commands.py               What is written to the thermostats, handing them back, and the changes by the user
│   └── issues.py                 Repairs: thermostats, valves and a heating plant that do not take what was set
├── learning/                     Stored learning (kept between restarts)
│   ├── room.py                   One room: valve, cooling, heat-up, usual level, humidity, open windows
│   └── house.py                  The house: daily means and meter readings, the nights, comfort
├── model/                        Pure maths without Home Assistant (°C, K, hours, kWh, UA in W/K)
│   ├── heat_loss.py              The heat loss fits, their check against the meter, the cooling curve
│   ├── advice.py                 The advice on the supply temperature and the return limit from the valve demand
│   ├── setback.py                The economics of a night setback: tariff, heat-up, the simulated saving of each depth
│   └── forecast.py               The year's heat and its projection, the night's outdoor temperature, when the nights are
├── nights/                       Night records and the plan for the next night (plain dicts and pure functions)
│   ├── records.py                What a setback did: from the night's samples to the finished record
│   ├── heat_up.py                How fast the house heats up again, learnt from the last nights
│   └── plan.py                   Test depths, cap, recovery start, the check of the plan's models
├── dashboard/                    Generated sidebar dashboard (Degree Dealer's own cards), editable in the UI
│   ├── charts.py                 The cards: heading, text, status rows and the charts with their data
│   ├── views.py                  The overview, settings and analysis pages, their markdown templates and setting groups
│   └── setup.py                  Texts, the saved copy, setting up, resetting and removing the dashboard
├── dashboard_repair.py           Repair for a saved dashboard copy that still has the old built-in cards
├── cards.py                      Serves frontend/degree-dealer-cards.js (static path + extra JS url)
├── frontend/                     degree-dealer-cards.js: the bundled cards (heading, markdown, status, chart)
├── texts/                        Dashboard texts per language ([[key]] in the templates)
├── strings.json / translations/  Home Assistant's own texts per language
├── discovery.py                  Finds the usable entities of an area
├── house_sensors.py              Pure logic: whether a chosen house sensor (supply, return, outdoor, heat meter) gives no value; the repair is raised by the coordinator
├── temperature_units.py          Which unit is a temperature: a number in another unit (W, %) is never read as °C
├── history.py                    First start / button: statistics + replay of recorded states
├── control.py                    Pure logic of the thermostat control: targets, heat-up in steps, regulation, what is written
├── weekly.py                     Pure logic of the house's weekly plan: what it gives now and next, preheat and early stop
├── outlook.py                    Pure logic: the plan for the next 3 days shown on the Overview, by the control's own rules
├── automation.py                 Pure logic of the control's options: summer stop, way home, valve exercise
├── heat_source.py                Pure logic of an extra heat source: prices, when it runs, what it has saved
├── heater_control.py             Runs the extra heat sources: prices, calls, BattMind's battery hold, repair
├── valves.py                     Sets the rooms' valves directly: the opening, whether the valve keeps it, giving it back
├── plant_control.py              Writes the return limit or supply reference and runs a boiler's relay, giving both back
├── cold.py                       Pure logic: whether a cold spell is on
├── openings.py                   A window contact's last state while it does not answer
├── open_window.py                Pure logic: when an open window only costs heat; informs only, never controls
├── returns.py                    Pure logic: the usual return, learnt from past absences
├── comfort.py                    Pure logic, measurement only: time each room held its target, check of 1/3/6 h predictions
├── notifier.py                   Messages about faults and the weekly report
├── services.yaml                 The actions set_weekly_plan and hold_temperature (registered in __init__.async_setup)
├── climate.py                    One climate entity per controlled room: its target
├── number.py                     Rooms' offset, the weekly plan's temperatures per weekday, settings with a value
├── select.py                     House mode, settings that are a choice
├── datetime.py                   The holiday's end
├── time.py                       When the night starts and ends, per weekday
├── button.py                     Learn from history, export history (CSV), export debug file, reset dashboard (drops the edits made in the UI)
├── llm_tools.py                  The read-only AI API and its tools
├── llm_control.py                The AI API that may make changes: holiday and boost, each with a preview and a code
├── llm_state.py                  The AI codes, change log and hourly limit, in memory only
├── debug_export.py               The debug file: diagnostics and 3 days of history, room names replaced, for administrators
├── history_export.py             The history as CSV: one row per day and one per night (`docs/history-csv.md`)
├── download.py                   Signed download links and the view for the debug file and the history CSV, for administrators only
├── diagnostics.py                Diagnostics download: options, latest calculation and learning, room names replaced
├── entity.py                     Base entity (device, translation key)
├── meters.py                     Dansk Fjernvarme: daily energy statistic, motivation tariff, per-day sensors
├── health.py                     Pure logic: faults (radiators, valves, slower heating), extra heat, airing, schedule hints, why learning waits
├── mould.py                      Pure maths: humidity at the coldest surface, mould risk, lowest temperature without mould
├── savings.py                    Pure logic: what the lower temperatures save, and the cost without them
├── suggestions.py                Pure logic: suggestions shown only when the data shows them (a degree lower in the day, a room too warm with its valve closed, sensors that disagree)
├── earlier.py                    Pure logic: the night setback the thermostats had before Degree Dealer, and what it saved
├── solar.py                      Pure maths: the sun's elevation, the sunshine from the cloud cover or a solar power or irradiance sensor
├── sensor.py                     The published sensors
└── switch.py                     Control thermostats, room regulation, the rooms' settings, Try setbacks (test nights at 1, 2 and 3 K, step by step up, off by itself once nothing is left to try)

tests/                            Pytest suite
├── conftest.py  Shared fixtures: a living room and a bathroom with thermostats, sensors and a heating plant
├── test_init.py / test_config_flow.py  Setting up the entry and its sensors; the config and options flow and finding an area's entities
├── test_control.py / test_control_options.py / test_automation.py  The control's pure logic, its options with thermostats, and the summer stop, way home and valve exercise
├── test_controller.py  The thermostats are written only when they should be, and never left in a bad state
├── test_valves.py / test_plant_control.py  Valves set directly; the return limit, supply reference and boiler relay
├── test_hold_temperature.py / test_permissions.py  The action hold_temperature; what only an administrator may press or switch
├── test_weekly.py / test_outlook.py  The weekly plan, and the plan shown for the next 3 days
├── test_returns.py / test_room_presence.py  The learnt return, and a room with presence entities of its own
├── test_cold_snap.py  A cold spell holds the setback back
├── test_heat_source.py / test_heater_control.py / test_heater_setup.py  An extra heat source: pure logic, switching it, its settings and dashboard
├── test_heat_sources.py  What heats the house: district heating, gas, a heat pump, or only the thermostats control the boiler
├── test_learning.py / test_history.py  Learning from samples, and from the recorder (statistics and the replay)
├── test_dst_regression.py  Daylight saving: the replay, the day and night records and the cooling curve
├── test_model.py / test_model_check.py / test_solar.py / test_forecast.py  The heating model, its check against the nights and the meter, the sun, the night's forecast
├── test_nights.py / test_night_plan.py / test_night_curve.py  Night records, the plan fixed for a night and its tested depths, the predicted curve
├── test_heat_up.py / test_heat_after.py  The heat-up rate and dead time; a night that heats up after its end
├── test_savings.py / test_earlier.py / test_year_cost.py / test_meters.py  Savings, the setback before Degree Dealer, the year's cost, the meter data
├── test_health.py / test_problems.py / test_house_problems.py  Faults and hints: pure logic, in a running integration, of the whole house
├── test_house_sensors.py / test_house_sensor_issues.py / test_house_sensor_room_issues.py  Sensors that give no value: the rule, the house's repairs, the rooms' and plant's repairs
├── test_openings.py / test_open_window.py / test_window_drop.py / test_contact_memory.py  Windows: contacts, when airing is done, a fall in temperature, a contact that stops answering
├── test_comfort.py / test_mould.py / test_suggestions.py / test_notifier.py  Comfort, mould risk, suggestions, messages and the weekly report
├── test_dashboard.py / test_dashboard_data.py / test_dashboard_repair.py  The generated dashboard, the attributes it reads, the repair for an old saved copy
├── test_cards_loader.py / test_frontend_cards.py / test_frontend_js.py  The bundled cards: serving them, text checks, and running frontend/*_test.js with Node
├── frontend/  JavaScript tests of the cards and their fixture (`tests/frontend/README.md`)
├── test_llm_tools.py / test_llm_control.py  The AI tools: read-only, and the ones that make changes
├── test_debug_export.py / test_diagnostics.py / test_history_export.py / test_issue_report.py  The debug file, diagnostics, the CSV files and the GitHub issue link, without private data
├── test_recorder_attributes.py / test_temperature_units.py  Large lists left out of the recorder; which unit is a temperature
└── test_translation_parity.py  Same keys and placeholders in every language (texts and translations)

docs/design.md                            The design and the reasons behind it
docs/ai-tools.md                          The AI tools, for users
docs/history-csv.md                       The columns of the CSV export
docs/development/                         Contributor and agent reference (this folder)
.github/workflows/validate.yml            CI: hassfest and HACS validation
.github/workflows/tests.yml / lint.yml    CI: pytest; Ruff for errors only
.github/workflows/release.yml             Attaches the integration's zip to published releases
.github/workflows/delete-beta-releases.yml Deletes beta releases
.github/check_version.py                  Fails on a release version Home Assistant refuses to load
pytest.ini / requirements_test.txt        Pytest configuration and pinned test deps
```

Use this as a map, not an exhaustive inventory; check the current files before
editing.
