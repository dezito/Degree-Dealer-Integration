# Degree Dealer for Home Assistant

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz/docs/faq/custom_repositories/)
[![GitHub Release](https://img.shields.io/github/v/release/dezito/Degree-Dealer-Integration)](https://github.com/dezito/Degree-Dealer-Integration/releases)
[![Downloads](https://img.shields.io/github/downloads/dezito/Degree-Dealer-Integration/total)](https://github.com/dezito/Degree-Dealer-Integration/releases)
[![License](https://img.shields.io/github/license/dezito/Degree-Dealer-Integration)](LICENSE)
[![Buy Me A Coffee](https://img.shields.io/badge/Buy%20Me%20A%20Coffee-support-FFDD00?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/dezito)

Heating optimisation that only deals out the degrees that pay off.

Degree Dealer works with district heating, a gas boiler, a heat pump, and an older boiler that can only be controlled
through the radiator thermostats. It began with district heating, where it aims to get as much heat as possible out of
every litre of water:

- **Low return temperature**: keeps the supply temperature as low as the house allows, so the
  water goes back to the utility cold.
- **No overshoot**: brings rooms back up to temperature gradually and on time, instead of opening
  every radiator valve at once.
- **Setback only when it pays**: night setbacks are advised only when the predicted saving beats
  the cost of recovering (return temperature tariff, comfort and the lowest room temperature).

> Status: measures, learns and advises, and can control the thermostats (off until you turn it on,
> see [Controlling the thermostats](#controlling-the-thermostats)). It can also adjust the heating controller and turn a
> boiler on and off (each off until you turn it on, see [Controlling the heating plant](#controlling-the-heating-plant)).
> Until then the supply and return limit are advice. See [docs/design.md](docs/design.md).

## Setup

Add **Degree Dealer** under *Settings → Devices & services*. The flow asks for:

1. **Heating plant**: what heats the house (see [Heat sources](#heat-sources)); supply and return temperature
   (needed for district heating, optional for the others; every temperature sensor, also a room's, is
   converted to °C from the unit it gives, a thermostat's from Home Assistant's unit system when
   its state was written, also in the history after the unit system was changed),
   outdoor temperature (sensor or weather
   entity, whose temperature counts only while it has been updated within three hours and is
   converted to °C from the unit it gives; with a weather entity that has an hourly forecast,
   the night setback adds the forecast's change from now to the night to the outdoor
   temperature now), optionally a solar
   power or irradiance sensor for the sun in the heat loss fit (without it the weather entity's
   cloud cover is used), and what the controller can control:
   - **Return temperature limit** (default): directly connected district heating, where the
     supply comes from the utility and the controller can only limit the return by throttling
     the flow. Optionally the controller's current return limit entity and the limits.
   - **Supply temperature**: mixing loop, heat exchanger, boiler or heat pump. Optionally the
     controller's supply reference and the limits.
   - **Nothing**: only monitoring and the night setback.
2. **Rooms**: choose Home Assistant **areas**. For each area Degree Dealer finds the thermostats,
   temperature sensors, valve demand sensors (add a valve that can be set yourself), windows/doors, motion/presence and humidity
   sensors in it. Check and adjust them, and optionally keep a room out of the advice
   (e.g. a bathroom with floor heating).
3. **Meter data** (optional): a [Dansk Fjernvarme](https://github.com/DKAnord/fjernvarme-dk-ha)
   energy sensor (e.g. *Energy (latest day)*; the heat of each day is then read from its daily
   statistic), a heat meter reading (Wh/kWh/MWh/MJ/GJ) or a sensor with one day's heat and its
   `date` attribute; how many days a meter reading arrives late; the utility's expected return
   temperature or a fixed target; and Dansk Fjernvarme's *Motivation tariff* sensor (the return
   tariff is settled on the year's return temperature; its price replaces the fixed tariff). The
   tariff is only trusted while the meter's newest day is at most three days old. Without it a
   recovery is charged its whole rise at the fixed tariff or the tariff's last price, whichever
   is higher; with neither, no setback is advised. Another heat source than district heating has no expected return and no
   tariff here, but the heat per unit on its meter.
4. **Economy and setback**: heat price (or the price of the fuel or power), return temperature tariff (district heating), lowest room
   temperature, largest setback, the minimum saving and the setpoint margin (how far below its
   setpoint a room still counts as having reached it). The heat loss coefficient can be set by
   hand when there is no meter data. Optional for the dashboard's year: the aconto per month and
   the fixed charges per year (subscription, power charge) it covers; with both (and a usable
   return tariff) the dashboard shows the expected settlement.
5. **Thermostat control**: the presence entities (persons, a zone or groups; one at home is enough).
   Each room's page has whether its thermostats are controlled, and optionally the presence entities
   of the room: once none of them has been home for 30 minutes, the room gets the away temperature even
   when others are home (the house's own away and holiday win; home mode holds). Nothing is written until the
   *Control thermostats* switch is on. The weekly plan with the night's times and all temperatures,
   and every option of the control, are on the dashboard's settings page and as entities.
6. **Dashboard**: whether to add the Degree Dealer dashboard to the sidebar.

Everything here can be changed later under *Configure*. It opens a menu with these pages: choose one,
and only that page is shown and saved (*All pages, one after another* goes through them as above).
Choosing another heat source on the heating plant's page brings the meter data and economy pages,
since its heat per unit and fuel price are asked again; the house's first extra heat source, chosen on
a room's page, brings the economy page for the price of power.

## Heat sources

Choose *What heats the house* on the heating plant's page. An installation from before this choice is district heating and
works as before.

| Heat source | Supply and return | Meter and price | What is different |
|---|---|---|---|
| District heating | Needed | Heat meter, price per kWh of heat | Everything below |
| Gas boiler | Optional | Gas meter (m³, ft³, CCF, MCF or kWh), price per unit | A low return makes the boiler condense: a target can be set. Heating back up after a setback is counted 5 % dearer |
| Heat pump | Optional | Power meter (kWh), price per kWh | Heating back up is counted 15 % dearer, so a setback pays less often; a new installation starts with *Only as low as it pays* |
| Older boiler (oil, pellets, wood) | Optional | Optional: litres, gallons, kg or kWh, price per unit | Nothing is advised for the boiler. Only the thermostats are controlled, and the boiler's switch if you choose one |

*Heat per unit on the meter* turns the meter's reading into heat: about 10.5 kWh per m³ of gas, 3 kWh per kWh of power for a
heat pump, and 8.5 kWh per litre of oil after the boiler's own loss. The setup suggests them; the gas bill or the heat
pump's yearly efficiency is better. After choosing another heat source on the dashboard, enter the heat and the price per
unit again: until then a meter in kWh counts as heat, a fuel meter is not read, and the old price per kWh of heat is used. For pellets it is about 4.5 kWh per kg, and 1 for a meter that counts heat or for gas in kWh. A new value also converts the days
already learnt from the same meter. Without a meter everything works except the measured heat and money: enter the heat loss coefficient by hand.

The 5 % and 15 % are cautious estimates, not measured in your house. The return temperature tariff exists only for district
heating.

## Learning from the history

The first time, Degree Dealer learns from Home Assistant's recorder as far back as it has data,
in the background:

- **Long-term statistics** (kept forever for sensors with a state class): daily means of the
  room temperature sensors and the outdoor sensor and the daily meter reading, for the days
  before the recorded states. They feed the heat loss coefficient.
- **A night setback you already had**: the recorded states show when each room's thermostats were
  lowered at night, by weekday and how far. For the days before them the hourly statistics of the
  room temperature sensors show whether the room really got colder then and warm again, and what
  that saved is in the history of the savings. In doubt it counts too little: a room without a
  temperature sensor or with an extra heat source counts as not lowered, and an earlier schedule with
  other times gives less or nothing. A day without those temperatures, or before the heat loss coefficient is learnt, gets a rougher
  estimate, marked with ≈: the thermostats' usual setback on that weekday, and the day's own heat less hot water.
- **Recorded states** (as many days as the recorder keeps, `purge_keep_days`): replayed in
  5 minute steps through the same code as the live updates, so the cooling time constant,
  heat-up rate, comfort temperature and recent days are learnt as if Degree Dealer had been
  running.

If the first replay did not finish (Home Assistant restarted while it ran, the recorder was not ready yet, or it failed), it
starts again at the next start, until it has finished once or 7 days have been learnt: the replay
replaces what was learnt, so it never runs by itself over more than that. The button always can.

Only days below 12 °C outside are used for the heat loss coefficient (on warmer days sun and
people heat the house). Each day's sunshine comes from the optional solar power or irradiance
sensor of the plant (best the panels' DC input, without a battery), else it is worked out from
the sun's elevation and the weather entity's cloud cover. By day a sensor value that has not
changed for an hour, or a weather entity not updated for three hours, has stopped and counts as
no sun known (a real solar sensor changes within minutes); a second fit takes the sun's heat
through the windows out. Its coefficient is used once it predicts the meter's days better than
the fit without the sun (see the heat loss sensor below), which takes about five weeks of
heating days; *Learn from history* keeps the sun already measured. The button **Learn from history** forgets what was learnt and starts
over, e.g. after changing rooms or sensors. It keeps tonight's fixed setback, the *Try setbacks*
switch and the nights recorded live (with their plan and whether the house was warm in time);
the replay only adds nights they lack.

## Dashboard

Degree Dealer adds a dashboard to the sidebar (in Home Assistant's language: English, Danish,
German, Polish, Ukrainian, Dutch, Swedish, Norwegian, French, Finnish, Spanish or Italian). It uses
Degree Dealer's own cards (headings, text, status rows and graphs, in the style of BattMind and
Cable Juice Planner), which come with the integration: no other cards or Lovelace resources are
needed.

The first two pages are short and in plain words; everything behind them is on the third.

- **Overview**: a graph of the last 4 days (outdoor, indoor, heat demand and the nights) with the next 3 days below
  it (what the plan gives the house from now on: day, away periods, tonight's setback and heat-up, a holiday; see
  *Weekly plan* below); the thermostat control (the *Control thermostats* switch, the house mode, the holiday's end and
  each room with its setpoint and temperature) with the status below it: tonight's setback and the advice for the
  heating plant in two boxes, what the lower temperatures have saved this year, and what looks wrong with the radiators
  and thermostats with suggested changes to the weekly plan, then *Improvement suggestions* only while there is one (see
  *Suggestions* below); and the history: the last 10 days' heat, its cost, what it
  would have cost without lowering the temperature and the saving, with older days and all months folded away.
- **Settings**: every option in groups, to change right there (administrators only, except the house mode, the
  holiday's end and each room's boost and offset): temperatures and times (the weekly plan, home, away and holiday,
  days off), the control of the heating (thermostats, the night, warm in time, changes by hand and boost, summer,
  windows and valves), one section per room, prices and messages, and advanced (the heating plant, learning, resetting
  the dashboard, the history as CSV, the debug file). Only
  the choice of rooms, sensors and presence entities and the dashboard option itself are left under *Configure*.
- **Analysis**: the tables, the detailed graphs and the full explanations:
  - *Economy*: the saving with a graph of the cost with and without the lower temperatures, and this year's return
    against the tariff's penalty temperature with the year's heat, its cost, the whole year expected and, with an
    aconto in the settings, the expected settlement, and a graph of the return by month.
  - *Heating plant*: a graph of the last 4 days with the supply, the return, the recommendation and the controller's
    value too, and the status: the recommendation with its reason, heat demand, return above target and cooling, and
    the suggestions with how each is worked out.
  - *Night setback*: the night's plan, the nights tried per depth, last night, every depth's saving, tariff cost and
    net result with the *Try setbacks* switch, a graph of last night and tonight (the indoor temperature against the
    plan's predicted curve) and a table of the last 14 nights.
  - *House model*: what was learnt, the heat per degree day, also by month against last year, and a graph of the heat
    per day of the last 30 days the model check uses, measured against predicted.
  - *Comfort* and *Prediction check*: per room the share of the last 7 and 30 days it held its target (too cold and too warm
    shown separately, with the counted hours), and how well the house model predicted the room temperature 1, 3 and 6 hours
    ahead against the temperature unchanged.
  - *Rooms*: the mould risk with advice and whether airing dries a humid room now, and one section per area with
    temperature, setpoint, how much warmer than its setpoint it is kept, its usual temperature (a room without a
    thermostat or kept unheated, with how far it has come), valve demand, window/door (also open by a temperature
    drop), in use, humidity, the humidity at the coldest surface and the lowest temperature without mould tonight,
    time constant, fast drop, slow time constant and heat-up rate, what its learning measures or waits for, whether it
    counts for the advice, a graph of its last 3 days and the room's own entities.
  - *How it works*: the control, the automation and every setting in detail.

Every section has a *Read more* explaining what is shown. The dashboard follows the rooms when
you change them. You can edit it in the UI; your copy is then shown instead, until an administrator presses
*Reset dashboard* (Settings page, Advanced; also a button entity) or deletes it in the raw configuration editor:
the generated dashboard is shown again, with what newer versions add. A copy saved before Degree Dealer had its own cards raises a
repair that tells you how to get the new dashboard. The cards are also in the card picker for
your own dashboards (`custom:degree-dealer-chart-card`, `-status-card`, `-markdown-card`,
`-heading-card`, `-weekly-plan-card`); the chart card has the dashboard's graphs as presets (`preset: house`,
`heat_per_day`, `room` with `thermostat:` and optional `valve:` and `humidity:`, `year_return`),
with your own supply, return and outdoor sensors as options.

## Sensors

| Sensor | What it shows |
|---|---|
| Indoor temperature | Mean of the rooms; attributes per room (temperature, setpoint, valve demand, window, occupied, humidity, `surface_humidity` now and `surface_humidity_mean` over about a day at the coldest surface, `mould_risk`, `mould_min_temperature` for the coming night) |
| Mean setpoint | Mean setpoint of the rooms with thermostats: the target Degree Dealer gives a controlled room, otherwise the thermostat's setpoint; a frost setpoint (an open window, a stopped heating) is left out, and with none left it is unknown. Drawn next to the indoor temperature in the house charts |
| Heat demand | Valve demand of the most demanding room |
| Recommended supply temperature | Supply control: advised supply; attributes `action` (raise/lower/hold), `reason`, `current`, `key_room` |
| Recommended return limit | Return limit control: advised return limit; same attributes |
| Cooling (supply - return) | Supply minus return temperature |
| Return above target | The year's return minus the tariff's penalty temperature (attribute `basis`: `annual`, with `annual_return`, `penalty_temperature` and `year_kwh`), or the measured return minus the expected/target return (`measured`). Attributes for the year's money (all none while what they need is missing, never 0): `year_heat_cost` (`year_kwh` × the heat price), `year_tariff_cost` (the tariff's charge for the year's return so far over `year_kwh`, negative for a bonus; none without a usable tariff), `year_projected_kwh` (the heat to date plus the rest of the calendar year from the day after the meter's newest day, predicted by the heat loss model in use from last year's daily outdoor and indoor means (and sun, with the fit with the sun) of the same dates; only when they cover at least 90 % of the days left), `year_projected_cost` (that heat × the heat price, the tariff charge at the year's return now and the fixed charges; none without a usable tariff), and with an aconto: `aconto_paid` (the months begun this year), `aconto_year` and, only with the fixed charges set too, `settlement` (the year's aconto minus `year_projected_cost`: positive is money back). Without a return tariff sensor there is no expected cost or settlement. Attribute `months`: the last 24 months with data (`month`, `return`, `year_return` year to date, `kwh`), the return measured by the plant's return sensor, each day weighted by its heat (not the utility's volume weighting) |
| Heat loss coefficient | UA in W/K, learnt from daily meter data against indoor-outdoor temperature; outlier days are left out (`days_rejected`). Attribute `energy_check`: each of the last 30 days the fit uses (below 12 °C) predicted with the fit of the days before it only, against the meter (mean predicted and measured kWh per day, mean error, and the mean and median absolute error of one day; the dashboard shows the median). It checks the learnt coefficient, also when one is set by hand. Attribute `sun`: the fit with the sun (coefficient, `sun_gain`: m² of window facing the sun as a whole, or kWh of heat per kWh of solar power when `sun_kind` is `power`, base load, days, R², `in_use`); `energy_check.sun` compares it with the fit without the sun on the same days, and once it predicted at least 20 days better the coefficient is the one with the sun (`source` `learnt_sun`). Attribute `energy_days`: those days one by one (`date`, `measured` and `predicted` kWh, oldest first; of the fit in use), and `kwh_per_degree_day`: the coefficient in use × 24 h ÷ 1000, the heat a day one degree colder outside costs |
| Comfort | Shadow measure, nothing is controlled by it: the share of the counted time the rooms held their target over the last 7 days (the state, in %; none until 12 counted hours). Attributes `house` (`7` and `30`: `ok` (held the target), `cold` (more than the setpoint margin below it), `warm` (more than 1 K above it), each in %, and `hours` counted; not counted: an open window, extra heat, heating off or frost, missing data, the warm-up after a raised target), `rooms` (the same per room, `area_id`, `name`, `ok_7`, `hours_7`, ... for 30 days too) and `predictions` (the prediction check, see *Analysis*: per kind (`cool`, `hold`) and hour (1, 3, 6) the checked `n`, the mean absolute error `model_mae` and `baseline_mae` (unchanged temperature), and the mean `model_bias`/`baseline_bias` (predicted minus measured, K), plus `discarded`) |
| Cooling time constant | How slowly the house cools down (learnt at night while the setpoint is below the room temperature and the valves are closed; a measurement in which the room warms up is dropped); attributes `fast_drop`, `fast_time_constant` and `slow_time_constant` for the two stages of cooling (the night setback cools the house with them once the model check shows they predict better, see `cooling_model`) |
| Heat-up rate | How fast the house heats up again after a night setback (K/h), for the coming night: the lower quartile of the last five nights' recoveries within 30 days, once three nights are measured, at the night's outdoor temperature; 1 K/h until then. Once three of those nights had a dead time (from the start of heating until the house rises) and the others were warm again within the time those give, the rate after it, and `recovery_start` allows for the dead time plus 20 minutes instead of 30 minutes. Attributes `learnt`, `learnt_rate` and `learnt_outdoor` (the rate learnt and the mean outdoor temperature of its nights), `night_outdoor`, `slope` (K/h per K outdoor) with `slope_source` (`nights`: once the dead time is learnt, fitted to the rates after it of six nights within 30 days over at least 3 K, faster only within the outdoor temperatures measured, by at most a quarter and only with a forecast; `time_constant`: 1 ÷ the cooling time constant, at most 0.1, only for a colder night), `limit` (the last limit that applied to tonight's rate: `slope` the slope at its limit of ±0.1, `measured` the outdoor temperatures measured, `faster` at most a quarter faster, `forecast` no forecast, `range` the rate's limits of 0.05-3 K/h; shown on the dashboard's row), `dead_time` (h) |
| Night setback | Setback in K for the coming night (in a house in °F shown in °F, as the two other differences, when the entity is created or Home Assistant updates the units of a changed unit system; one created before keeps K until °F is chosen in its settings, else an automation in °F must scale it by 1.8; the attributes stay in K and °C, and the dashboard's night setback section shows them in the setback's unit) (0 = not worth it), fixed an hour before the night and kept until it ends; unknown in a night that has no fixed setback. Attributes `mode` (`test`, `plan` (the weekly plan's night temperature), `advice`, `preview` before it is fixed, or none in a night without a fixed setback), `recovery_start` (when to go back to the day setpoint), `model_best`, `depth_cap`, `test_nights`, `return_rise`, `last_night`, `plan_curve` (the room temperature the plan predicts for tonight, `[time, °C]` every 30 minutes over the night; the preview's while the night is not fixed), `last_night_curve` (the one predicted for the last finished night, kept with that night only), `nights` (the last 14 nights recorded, newest first: `date`, the night window `start`/`end`, `depth` the thermostats really had, the plan's predicted `planned` depth and its `mode`, `lowest`, mean `outdoor`, `recovery_start`, `comfort_at`, `comfort_reached`, `return_rise`, `valid` and the `invalid` reason; none for a value not measured), `model_check` (shadow mode, it only chooses `cooling_model`: what the plans predicted for the last nights, against what they measured: how far the house cooled from where it started, saving in kWh, heat-up time and the forecast's outdoor temperature, each with the mean predicted and measured value, mean error and mean absolute error; only nights whose setpoints went as deep and whose heating started as planned; `two_stage`: on the same nights that started within 0.3 K of the house's usual start against comfort (the median of the last nights), the mean absolute error of the drop and of the degree hours below the night's start with the two stages of cooling and with the single time constant (only the room temperature is measured, not the heat), `distinct_nights` (those whose two predictions differed), `better` once at least three distinct nights show the two stages predicted the drop better, by 0.05 K to switch to them, and the degree hours at least as well, and `newest_night`; the plan uses them only while that night is at most 30 days old), `cooling_model` (`single`: the cooling time constant; `two_stage`: the fast drop, scaled by the night's indoor-outdoor difference, and then the slow time constant, used once `better`, with only the slow stage's degree hours as saving; the other model is worked out alongside and both are stored with the night's plan) with `two_stage_learnt`, `outdoor_temperature` with `outdoor_source` (the outdoor temperature the night is worked out with; `forecast`: the outdoor temperature now plus the weather entity's hourly forecast change from now to the night, or to the rest of it during the night; `current`: the outdoor temperature now, used without a forecast that is at most three hours old and covers three quarters of the night. Until this version `outdoor_temperature` was always the outdoor temperature now), `min_room_temperature` with `mould_raised`, `mould_room` and `mould_no_outdoor` (the lowest room temperature the setback keeps: the setting, raised where a room's coldest surface would grow mould, see *Mould risk*; without the night's outdoor temperature it is comfort, so no setback, and `mould_no_outdoor` is true), and saving, tariff cost and net per depth |
| Mould risk | Relative humidity (%) at the coldest surface (an outer corner) of the most humid room, as a mean over about a day: the room's water vapour at outdoor + factor × (room − outdoor), the factor being the *Temperature factor of the coldest surface* setting (0.7, the building code minimum). Attributes `level` (`ok` below 70 %, `elevated`, `high` from 80 %, where mould can grow), `room`, `night_min_temperature` and `night_min_room` (the lowest room temperature for the coming night of the room with the least to spare, and that room: the lowest at which the day's mean at its coldest surface, with the night in it, stays below 80 % and the night itself below 90 %, at the night's forecast outdoor temperature, else 3 °C below the colder of the evening's and the day's mean; only heated rooms with a humidity sensor and a thermostat count (one whose thermostat does not answer counts as at comfort), and until six hours of readings the reading now is used), `min_room_temperature` (what the night setback uses: the setting, raised for mould). Needs a humidity sensor in the room and six hours of readings |
| Heating problems | How many faults are found now. Attributes `problems` (`kind`: `cold_radiator`, `leaking_valve`, `no_progress`, `slower`, `offline`, `silent` or `battery`, with `room`, `entity_id` and `percent`), `airing` (the humid rooms, and whether the outdoor air is dry enough to help) and `suggestions` (changes by hand the weekly plan could make). See *Faults and hints* |
| Suggestions | How many suggestions the data shows now. Attribute `suggestions` (not recorded): `kind` `day_degree` (`temperature`, `days`, `hours_per_day`, `ua`, `kwh_month` and `cost_month`, none without a known heat price), `warm_idle` (`area_id`, `room`, `share` in % and `hours` counted) or `sensor_spread` (`area_id`, `room`, `spread` in K, `hours` and the room's `entity_ids`). See *Suggestions* |
| Days learnt | Number of days with recorded data; attributes about learning from the history |
| Export history (CSV) (button) | Writes the recorded days and nights to files for a spreadsheet and shows a download link to each (administrators only, see [docs/history-csv.md](docs/history-csv.md)) |
| Export debug file (button) | Writes the debug file and shows a download link and a link to report the problem on GitHub (administrators only, see Support) |
| Learn from history (button) | Start over from the recorder history (administrators only, and automations that run by themselves). A room's *Usual temperature* that the history has too few heated hours for (a holiday or summer longer than the recorder keeps) is kept from before |
| Try setbacks (switch) | Try 1, 2 and 3 K, three nights each, so the setback is learnt from real nights; then the model picks again. Step by step up: a depth only once the one below was warm again in time, and nothing beyond a depth that left the house cold in the morning in at least half of two or more judged nights (the model's own rule) or (with a learnt return rise) from the first depth the model says loses money. A test must leave two hours to cool before heating starts, and until the heat-up rate is learnt the setback is at most 1 K (also the model's pick). The tests only teach the model: it picks the night's depth itself in half degrees. It turns itself off, with a notification, the morning there is nothing left to try within the largest setback, the lowest room temperature and (with Control thermostats on) the weekly plan's deepest night temperature; limits that change from night to night (mould, a cold spell, the forecast, a depth that loses money or that the night is too short to heat up from, a heat-up rate not learnt yet) keep it on. Only administrators (and automations that run by themselves) can switch it. |
| Saved by lower temperatures | Estimate of what the lower temperatures (night, away, holiday) have saved this year, less the extra return tariff of heating back up. Attributes `year`, `total` and `months` (the last 24): `kwh`, `cost`, `cost_without`, `saved_cost`, `saved_kwh`, `percent`, `days` (of the meter) and `counted` (days with a known saving), `estimated` (those of them from before the recorded states), `assumed` (those with the rougher estimate, ≈); `history`: the last 60 days, also with `setpoint_mean` (what the thermostats were set to), `setpoint_drop` (how far they were lowered) and `setpoint_assumed` (the usual ones, not that day's) |
| Cost without lowering | What this year's heat would have cost with the rooms at their day temperature all the time; days without a known saving count as nothing saved |
| Weekly plan | What the house's plan gives now (`day`, `night` or `away`). Attribute `week`: the plan, as the action `degree_dealer.set_weekly_plan` takes it. Attribute `next_days`: what the control gives the house from now for 3 days (72 hours; a night after tonight shows what it would get if it were planned now, with its own forecast, and `night_unplanned` when the forecast does not reach it yet), by its own rules and before each room's offset and mould limit, one row per stretch: `start`, `end`, `temperature` (in the house's unit) and `reason` (`day`, `away_period`, `preheat`, `night`, `night_no_setback`, `night_unplanned` for a night still to come without a plan, `recovery`, `away`, `holiday`, `cold_snap`, `summer`), and `fixed` (false for a night whose plan is only a preview). Only what is known now: the house mode with the holiday's end, a cold spell and the summer stop as they are; not whether somebody comes or goes (`nobody_home`: the presence holds the house lower now), not a day off the workday sensor tells of only that day, and no early stop (it needs the rooms' temperatures). The heating up before a change is shown at its earliest (from the plan's own temperature, at the house's heat-up rate: a warmer room starts later), and heating up in half-degree steps is shown with the temperature it heats up to. Worked out with each update of the control. `applied`: whether the thermostats are controlled. None of these is recorded |
| Settings (numbers, times, selects and switches) | The weekly plan's times and temperatures for each weekday, the options of the control, the messages, the setback's limits, prices, the plant's limits and mode, and per room whether its thermostats are controlled and whether it is kept out of the advice, for administrators. What is also under *Configure* has the same value in both places. A change applies at once; a night already fixed keeps its plan; if the night's times change while it runs, its heat-up moves with them |

## Controlling the thermostats

Degree Dealer can be the one that sets your thermostats: weekly plan, night setback, away and
holiday, open windows and room regulation. It works with any thermostat that is a `climate` entity
with a target temperature.

1. Under *Configure*, choose which rooms it controls (all with a thermostat from the start), and set
   the weekly plan on the dashboard's settings page (see below).
2. Turn off your own automations for those thermostats, and the schedule in the thermostats' own
   app: two controllers would work against each other. Degree Dealer cannot see that for you.
3. Check each room's offset from the plan. The first one is what its thermostats' setpoint is above or
   below the plan's day temperature then (in whole and half degrees).
4. Turn on *Control thermostats* (administrators only, and automations that run by themselves).

Turned off again, or when the integration is removed, the thermostats get the day temperature.
Disabling the integration leaves them as they are, so turn the switch off first. A thermostat that
is offline at that moment, or fails, gets it when it is back within a day, unless somebody has set it meanwhile.

| Entity | What it does |
|---|---|
| Control thermostats (switch) | Off: nothing is written, the rooms' climate entities only show what the plan would be |
| *Room* (climate) | The room's target. A change holds until the plan's next change; the preset *Plan* goes back at once. Off sets the thermostats to 7 °C. Attributes `controlling`, `reason`, `offset` (what the regulation adds) and `sent` |
| *Room* offset (number) | How many K the room is kept above or below the weekly plan's temperatures |
| *Room* boost (switch) | Extra heat for a while, then back by itself |
| House mode (select) | *Automatic* follows the presence entities (away after 30 minutes with nobody home), *Home*, *Away*, *Holiday* |
| Holiday ends (date and time) | Heating starts early enough, by the learnt heat-up rate, for the house to be warm then |
| Night temperature (select) | *Always the weekly plan's* (the default): each night has the plan's night temperature, whatever it saves, as deep as the night leaves time to heat up from. The minimum saving and the largest setback are not used, but the safe limits are: at most 1 K until the heat-up rate is learnt, less after cold mornings, no setback without an outdoor temperature. *Only as low as it pays*: the setback that saves most, never below the plan's night temperature |
| Holiday temperature (number), heating up after the night (select), room regulation (switch) | For administrators; a change applies at once |

### A temperature with its own end

The action `degree_dealer.hold_temperature` sets a room (its climate entity) until a time of day or for a duration, at
most 7 days, whatever is chosen for changes by hand. It waits while nobody is home. The attribute `held_until` shows the end.

```yaml
action: degree_dealer.hold_temperature
target:
  entity_id: climate.degree_dealer_living_room
data:
  temperature: 21
  until: "22:30"  # or duration: "01:30:00"
```

### The weekly plan

One plan for the house, on the dashboard's settings page. Each weekday has:

- a **day**, a **night** and an **away** temperature: the base temperatures (21, 18 and 18 °C from the
  start). Each room adds its own offset to all three.
- when its **night ends** (that morning) and **starts** (that evening; a time before noon is after
  midnight). The night's times count without the control too, for the advice and the learning.
- up to six **away periods** in which the house is expected to be empty: they have the away
  temperature, also when somebody is home. Whenever nobody is home the rooms have it too.
  A period ends when the night starts.

On the dashboard each day has its own *Away* box: the temperature, a switch for being away at fixed times that day,
and from when to when. A day can be copied to the weekdays, the weekend or all days.

Every value is also an entity for each day (`Monday: day temperature`, `Monday: night ends`), except the
away periods. An automation can change any part of the plan:

```yaml
action: degree_dealer.set_weekly_plan
target:
  entity_id: sensor.degree_dealer_weekly_plan
data:
  monday:
    day_temperature: 21
    night_start: "22:30"
    away_periods:
      - from: "08:00"
        to: "15:30"
```

### Options

All off or as before from the start, on the dashboard's settings page, for administrators:

| Option | What it does |
|---|---|
| Preheat | Heats up before an away period or the night ends, by each room's measured heat-up, at most 6 hours before; off: heating starts when they end, and the night's setback lasts until the rooms are warm again (only with *Control thermostats*) |
| Stop early | Lowers up to 2 hours before an away period when the room stays within 0.5 °C until then, by its learnt cooling. Needs the outdoor temperature |
| A change by hand holds | Until the plan's next change (the default), for some hours, or until the preset *Plan* is chosen. The two longer ones wait while nobody is home |
| Boost: extra heat, duration | What a room's *Boost* does (2 K for an hour) |
| Summer stop | 7 °C while the outdoor temperature, averaged over about a day, is at the limit (17 °C) or above; heats again 1 °C below it, and in a room colder than the lowest room temperature or its mould limit. Without an outdoor temperature for 6 hours the heating is on |
| Lower at a temperature drop | In rooms without a window contact: 7 °C while the room counts as open by a fall of 1 °C within 15 minutes |
| Valve exercise | Once a week between 10 and 16 the valves of one room at a time open for about 5 minutes. A change by hand in those minutes is lost |
| Distance to home, heat up within | Starts the heating when somebody on the way home is within the distance and has come clearly closer, for at most 2 hours. Any distance sensor, such as the *Proximity* integration's |
| Heat up for the usual return | Learns from the house's own absences (1 to 24 hours) when somebody is usually back, and heats up in time, at most 6 hours before. Needs 3 alike on the same weekday, or 5 on weekdays or in the weekend. An hour after the time without anybody home the house is lowered again. Not for a time the plan has as night or away, and it starts no extra heat source. The times are kept for 8 weeks and deleted when it is turned off. The expected time is shown on the overview to every user, and is not recorded |
| Workday sensor, a day off follows | A weekday that is a day off (the *Workday* integration) has the temperatures and away periods of Sunday or Saturday. The night's times stay the weekday's |

### How it works


- **Night**: the setback of the night plan below what the room's day ended with, from the start of
  the night to `recovery_start` and never below the plan's night temperature; then up again at once or 0.5 K at a time, the next step when the room
  is within 0.2 K or after 30 minutes. In steps the valves do not all open fully, which keeps the
  return low. The plan's day waits until the night is over. A night without a fixed setback has none.
  During a night a higher night temperature counts at once, a lower one from the next night.
- **By hand**: a temperature changed at a thermostat holds until the plan's next change; in the night,
  until the night ends (or longer, see *A change by hand holds*). A setpoint below 10 °C at a thermostat is its own window mode or frost
  protection and is left alone, and so is a thermostat that is switched off.
- **Room regulation**: a thermostat measures at the radiator. In a room with a temperature sensor of
  its own the setpoint is moved by up to 3 K until that sensor reaches the target. The learning uses
  the target, never the moved setpoint.
- **After the night** a room heats up to what the plan gives in the morning.
- **Few writes**: a planned change is sent at once, the regulation at most every 15 minutes and only
  for a clear change. A setpoint the thermostat does not show is sent three times, then a repair names
  the thermostat and it is tried once an hour.

### Controlling the valves directly

Some thermostats have a setting for how far the valve opens, as a `number` from 0 to 100 % or a `valve` entity. When a room has
such an entity among its valves (under *Configure*) and a temperature sensor of its own, the switch *Control the valve directly*
in the room's section of the settings page lets Degree Dealer set the opening itself. It is off from the start, and does
nothing while *Control thermostats* is off.

- The opening follows the room's own sensor and learns how open the valve usually has to be. It is sent at most every 10
  minutes and only for a change of 5 percentage points; a large change, an open window and the valve exercise at once.
- The thermostat's setpoint is kept 1.5 °C above the target meanwhile, so the thermostat does not close the valve itself.
- Degree Dealer goes back to setpoints, and gives the valve the opening it had before, when the room's sensor has been silent for
  2 hours, a thermostat of the room is off, the switch is turned off, or Home Assistant stops.
- A valve that is offline gets its earlier opening when it is back, and one that does not take it is tried once an hour.
- Many thermostats move the valve themselves, whatever was sent. When the valve does not keep the opening, the room goes back to
  setpoints, a repair names the valve, and it is tried again after a day.

The switch's attributes `active`, `opening` and `reason` show what it does now.

> [!NOTE]
> If Home Assistant crashes or loses power, the valve stays where it was until Home Assistant is back. With a `number` that is
> only a limit, the thermostat still closes at its setpoint. A valve without a thermostat of its own does not: use it only
> where the heating has another limit.

### Extra heat sources

A room can have an electric heater (a switch) or a heat pump (a climate entity) besides its radiators. Degree Dealer uses
it when its heat is cheaper than the house's own, whether that is district heating, gas or something else.

1. Choose it on the room's page under **Configure**, with its power and the heat a kWh of power gives (1 for a heater,
   about 3 for a heat pump). The room needs a temperature sensor of its own, and thermostats that Degree Dealer controls.
2. The price of power comes from [BattMind](https://github.com/dezito/BattMind-Integration) when you have it. Otherwise
   choose a price sensor on the economy page: money per kWh or MWh including taxes and transport (Energi Data Service,
   Nord Pool, Strømligning and alike), or a number helper for a fixed price.
3. Turn on **Use extra heat sources** on the dashboard's *Settings* page. It is off from the start.

| Setting | What it does |
|---|---|
| Extra heat must be cheaper by | The margin (5 %) |
| Longest run, pause after it | 60 minutes each, for a source that is a switch; 0: no limit |
| Extra heat stops at | The room temperature it never heats above (23.5 °C) |
| Spare the house battery while they run | Asks BattMind to keep the battery from discharging, so the power is the grid's. It needs a BattMind with the action `battmind.hold_battery`; with an older one the source waits while the battery may discharge. With more than one battery, all of them are asked |

A heat pump needs a meter of its own (the power or energy sensor on its page) before a saving is shown: it seldom uses what its
label says. A price in another currency than Home Assistant's, or a predicted one, is not used.

The room's sensor *extra heat* says why it runs or not, with the prices, the next cheap period and what it has saved.

> [!WARNING]
> Degree Dealer switches the heat source off when a window opens, a price or the room temperature is missing, nobody is
> home (a switch only), the control stops, and when Home Assistant stops. It cannot do so if Home Assistant crashes, loses
> power or loses the connection. Use only a heater with its own thermostat and overheating protection, a plug made for the
> load, and keep it clear of anything that can burn.

## Controlling the heating plant

Both parts are off from the start, only for administrators, and work without *Control thermostats*.

### Adjust the heating plant

Writes the advice to the controller. Choose the setting under *Configure*, on the heating plant's page: it must be a `number`
(or a number helper), not a sensor.

| Control | Choose | With a Danfoss ECL 120/220 (ECL Modbus integration) |
|---|---|---|
| Return temperature limit | *Return temperature limit* | *Heat return temperature reference* |
| Supply temperature | *Supply temperature reference* | *Circuit 1 maximum supply temperature*: the weather curve still decides below it |

Set the lowest and highest value on the dashboard first: Degree Dealer never sends anything outside them. (Your own value may be outside when it is given back.)

- **Slowly**: raised at most once an hour, when a room has been too cold with its valve open, and lowered at most every 3 hours by
  up to 2 °C. A supply temperature is also raised when it gets 3 °C colder outdoors, and what that added comes off again when it gets
  milder. Few writes, as a controller may keep its settings in flash memory that wears. A reload of Degree Dealer costs two.
- **Only when the valves say something**: not lowered in the night, while nobody is home, for 2 hours after, while a room's thermostat
  has said nothing for 6 hours (or never says whether it heats and has no valve position), or while no room needs heat. Not raised for rooms that are only heating up after the night, an absence
  or a higher setpoint (3 hours, 6 after an absence). A value
  the rooms were too cold below is not tried again for 7 days.
- **By hand**: a value changed at the controller is yours at once, and is left alone for a day. A value that does not stay after three tries
  gives a repair and a day's pause.
- **Given back**: your own value when you turn it off. When Home Assistant stops, or there has been no advice for 2 hours (no
  thermostat answers, or the return temperature is missing), only if it is the
  higher one, so the rooms do not get cold; afterwards it goes on from where it was.

> [!WARNING]
> If Home Assistant crashes or loses power, the last value stays in the controller. Choose a lowest value the house can
> be heated with.

### Control the boiler

For a gas boiler, a heat pump or an older boiler with a switch or relay that lets it heat the radiators (*Boiler switch* on the heating
plant's page). It is on while a room's valve is at least 15 % open and off when all are below 5 %; without a valve position, by
what the thermostat says or how cold the room is. A room that cannot be read, or whose thermostat has said nothing for 24 hours, counts as needing heat. The rooms are read every 5 minutes.

*Shortest run* and *shortest pause* (10 minutes each) spare the boiler. Switched by hand, it is left alone for 3 hours.
*Boiler when Degree Dealer stops* is what the switch is left at when Home Assistant stops, the control is turned off or an update
fails: on (the boiler's own thermostat decides) or off.

> [!WARNING]
> The boiler must have its own thermostat and safety devices, and the switch must not turn off hot water or frost protection. If Home
> Assistant crashes, the switch stays as it was. Turn the control off before the boiler is serviced: Degree Dealer would switch it on
> again. Turning it off may switch the boiler on once (*Boiler when Degree Dealer stops*); switched off after that, it stays off.

## Messages

Choose a receiver under *Messages to* on the settings page: a `notify` entity or action, such as the Home
Assistant app on a phone. Nothing is sent until then. *Messages about faults* sends each fault below, a
thermostat that does not take its setpoint, and an open window that only costs heat (below): once, after it has
lasted 10 minutes (a window at once), and again only after it has been gone for a day (a window: an hour, more
heat than the weather explains: a week). *Weekly report* comes on Sunday evening after 18: the week's heat, per degree day against the week
before, what the night setback saved by the house model, and how much needs attention. The messages name your
rooms, and the receiver's service can see them.

## Faults and hints

These work without the *Control thermostats* switch, except the suggested changes to the plan. All but
*no progress*, *no heat to the house*, *more heat than the weather explains* and *aired enough* also raise a repair, which goes away by itself.

- **Cold radiator**: the valve opened from closed and has been fully open for four hours, the room is
  below its setpoint and the supply is at least 8 K warmer than the radiator was, but the thermostat
  next to it has not warmed 0.5 K. Only for a thermostat that has been seen to follow its radiator (2 K
  within an hour of the valve opening), so never for floor heating with a wall thermostat. The room is left out of the advice, so it does not push the supply
  or the return limit up, unless most of the radiators are cold (then the water does not reach them).
  Needs the supply temperature and a valve position for each thermostat.
- **Valve that does not close**: closed for six hours after it was open, the last four in the dark, but the thermostat
  stands still at least 1.5 K more above the room than it usually does. That is learnt from three normal
  closings, so a valve that has never closed is not found. Needs a temperature sensor in the room apart from
  the thermostat. The dashboard names the rooms these two cannot be checked in.
- **No progress**: heated for two hours without getting 0.3 K warmer, 0.5 K or more below the setpoint.
- **No heat to the house**: at least two rooms want heat, and none of those gets warmer (no progress). Told as one
  fault instead of one for each room, unless the supply is measured to be hot.
- **More heat than the weather explains**: the last 7 days on the meter are at least 20 % and 3 kWh a day above what the
  up to 12 weeks before say for the same outdoor and room temperature, clearly more than a day usually differs.
  Needs 5 of the days and 14 before them. Guests, hot water or wind can be the reason too.
- **Aired enough**: a window or door contact has been on for so long that the open window only costs heat: when the air has
  dried (1 g/m³ or more, and hardly any in the last 10 minutes; needs a humidity sensor), the room is 3 K colder,
  or after 10 minutes at 0 °C outdoors to 30 at 15 °C, never above that. While the air is still drying it waits, at most 30 minutes.
- **Slower heat-up**: the median of the last 14 days is at least 25 % lower than in the 45 days before, at
  about the same outdoor temperature and heated up in the same way, with six heat-ups in each.
- **Thermostat**: no answer for an hour, nothing reported for a day, or a battery entity on its device below 20 %.
- **House sensor gone**: a chosen supply or return temperature, outdoor temperature or heat meter is missing, disabled,
  unavailable or unknown, gives no number (nan and inf count as no number), or, for a temperature, uses a unit that is no
  temperature (W, %, …; `°C`, `°F`, `K` and the common spellings count, a sensor with no unit is °C), or, for the heat
  meter, uses a unit it cannot read. Such a temperature is read as no value, never as °C. A temperature must be gone for 2 hours; the wait is counted from the first update after Home Assistant starts, so
  a restart starts it again. The heat meter must be gone for 36 hours, counted only while Degree Dealer runs (time with
  Home Assistant off does not count), and for at least 2 hours since the last start. The repair names the sensor and what
  Degree Dealer can no longer do without it. It goes away when the sensor works again, and it stays over a reload like the
  other repairs. Outdoor is no fault while a weather entity gives a temperature. Not checked: a sensor that stops but keeps its last value, and a heat meter read from its daily statistic.
  Nothing is controlled by it; not in the list of problems on the dashboard.
- **Room sensors, supply reference and return limit gone**: the same rules (no value for 2 hours, a unit that is no
  temperature). One repair lists the room sensors that are gone, as `Room (sensor)`. A room uses its other sensors while
  they work; with none left Degree Dealer uses the thermostat's own temperature, but does not fine-tune the room by it;
  without that the room has no temperature. The thermostat still follows the plan if Degree Dealer controls it. The supply
  reference and the return limit count only in their control mode and only when they are sensors (a number entity gets
  no message); each repair says that the measured supply or return temperature is used instead, and without a measured
  supply temperature the supply advice stops. While a message is ignored, a new sensor on the list is not announced.
- **Extra heat**: 0.6 K in 15 minutes with a closed valve (a stove, the sun) or 8 percentage points more
  humidity (a shower) pauses the room's learning and regulation, until an hour after the room last got
  warmer, at most a day.
- **Airing**: for a room at 60 % humidity or more, or close to a mould risk, whether the outdoor air holds
  at least 2 g/m³ less water. Needs a weather entity with humidity.
- **Weekly plan**: the same temperature set by hand at about the same time on three dates in three
  weeks, outside the night, is suggested as a change. Degree Dealer never changes the plan by itself.

## Suggestions

Shown only when the data shows them, as rough numbers (≈). Nothing is changed by them.

- **A degree lower in the day**: for the weekdays whose day temperature in the weekly plan is 22 °C or more, at most
  what 1 degree lower in their day periods saves a month in the heating season: the heat loss coefficient in use ×
  those days' day hours per week / 7 × 30 days, and that at the heat price when it is known (in a house in °F per
  1 °F: divided by 1.8). Only while the mean outdoor temperature of the last 7 learnt days (at least 3 with one) is
  below *Outdoor temperature of the summer stop*, also with the summer stop off. Not while the heat loss coefficient
  is not known, the summer stop is on, it is below 1 kWh, or Degree Dealer does not control the thermostats of every
  room that has them. Free heat from the sun and people makes the real saving smaller in spring and autumn, so it is
  an upper estimate.
- **Too warm with the radiator closed**: a room that over the last 7 days was more than 1 K above its target while its
  valve was closed (at most 1 %) and another room's valve was open (more than 1 %), for at least 30 % of at least 12
  counted hours. The heat comes from elsewhere (heating pipes, the heating plant, machines, the sun): turning the room
  down does not help.
- **Sensors that disagree**: a room with two or more temperature sensors (under *Configure*) that were on average
  2.5 K or more apart over the last 7 days, with at least 12 hours of readings (not while a window is open or there is
  extra heat). Degree Dealer uses their mean, so measure at sitting height and remove the wrong one. The dashboard shows
  each sensor's name and value now. When the room's sensors are changed, this count starts again.

## Using the night setback

With *Control thermostats* on, Degree Dealer applies the setback and this section is not needed.
Otherwise let your own automation apply it: at the
start of the night set the night setpoint to the day setpoint minus the *Night setback*
sensor, and go back to the day setpoint at its `recovery_start` attribute (or at the end of
the night when there is none). `recovery_start` is then early enough for the rooms to be warm when the
night ends. With *Control thermostats* on and *Preheat* off, Degree Dealer instead starts heating when the
night ends, and the rooms are warm again at `warm_at` (at most 8 hours later, or when the weekly plan
changes first): the setback, the mould limit and the record of the night then last until then, and the
lower heat loss after the night counts as a saving only until sunrise. When the sensor is unknown, keep your own setback. For example
(adjust the entities and the night window):

```yaml
triggers:
  - trigger: time
    at: "21:00:00"
    id: night
  - trigger: template
    value_template: >-
      {{ state_attr('sensor.degree_dealer_night_setback', 'recovery_start') is not none
         and now() >= as_datetime(state_attr('sensor.degree_dealer_night_setback', 'recovery_start')) }}
    id: day
  - trigger: time  # the end of the night, for a night without a fixed setback
    at: "07:00:00"
    id: day
actions:
  - action: climate.set_temperature
    target:
      entity_id: climate.living_room
    data:
      temperature: >-
        {% set day = states('input_number.day_temperature') | float %}
        {% set setback = states('sensor.degree_dealer_night_setback') | float(1.0) %}
        {{ day - setback if trigger.id == 'night' else day }}
```

Every night is recorded (the setback the thermostats had, the lowest temperature, whether the
house was warm again at the end of the night, or at `warm_at` when it heated up after it (within the setpoint margin of where it started, or
of the setpoint it went back to if that is lower, `setpoint_morning`, which a thermostat gone
in the morning does not lower; with a heat-up in steps the
house is warm again only at its last step), and the return rise), so a setback that leaves
the house cold in the morning is not used again (judged only when heating started at
`recovery_start` and the heat-up rate was learnt), and the return rise measured replaces the configured one after five nights
in which the house cooled at least 1 K (until ten nights it can only raise it). The night
window in Degree Dealer's settings must match your automation's.

The heat-up rate is learnt from these nights as your automation really runs them, so a
gradual heat-up (raising the setpoints in 0.5 K steps as the rooms catch up, which keeps the
valves from opening fully and the return low) is fine: `recovery_start` moves earlier to
match. The comfort temperature (attribute `comfort_temperature`) the night sets back from is the
mean day setpoint when the plan is fixed, kept through the night, and the night is recorded from
the mean day setpoint just before it, so a setpoint raised in the evening counts that night.
The recorded night is never set back from less than the plan's comfort, so setpoints lowered
before the night window do not hide a morning that missed comfort. A thermostat in window mode
(below 10 °C while the room's window is open, by a contact or a temperature fall) or one that
does not answer counts with its day setpoint from the last hour, so airing a room as the plan is
fixed does not move it; one put to frost counts at frost, as in the night, and one switched off
is left out at once. Only without any
setpoint (or in a night whose plan has none and no day setpoint from the hour before it) is it the
one learnt from setpoints unchanged for three hours.

The setback is for the house mean comfort temperature: a room with a lower day setpoint can go
below the lowest room temperature, so clamp each room in the automation if that matters
(`[day - setback, 17] | max`). Rooms with a humidity sensor and a thermostat are kept above mould by
their own setpoint: the setback is never deeper than the room with the least to spare allows,
judged as ISO 13788 does, on the day's mean at the coldest surface (80 %) with the night in it,
and the night itself at most 90 % (see the *Mould risk* sensor). Without the night's outdoor
temperature there is no setback for such a house. Set *Temperature factor of the coldest surface* lower (0.6) for a house
with cold corners or thermal bridges, higher (0.8) for a new, well insulated one.

While a window or door in a room is open, the room pauses learning and does not decide the
advice; an open window or door before the house is warm again leaves that room out of the
night's record for the rest of the night (the night is judged on the other rooms, without a
return rise or heat-up rate, and not in the model check); one opened after heating started,
or more than half of the rooms left out, makes the night unusable. A window or door counts as open only once it has been open for 3 minutes, so a door
opened briefly as someone passes does not leave its room out. A contact that stops answering keeps its last state for 6 hours;
if it was open, a controlled room is held at its lowest temperature meanwhile, not at 7 °C. Also without a window sensor, a room
is seen with a window open when its temperature falls 1 K or more within 15 minutes, to at
least 1 K below its setpoint and below where it was 15 to 30 minutes before, while it is at
least 5 °C warmer than outside; it then counts as open for 30 minutes after the last such fall
(the dashboard shows *Open (temperature drop)*). A room kept warmer than its setpoint (a
thermostat that follows another room's sensor or has a temperature correction, a room heated by
its neighbours or the kitchen) counts from its setpoint plus that: the lower quartile over the
last 7 days of how much warmer it was (a quarter of the hours were cooler, so hours of sun or
cooking do not raise it), measured once an hour outside the night, without an open window and
once the setpoint had stood for 3 hours, between 0 and 3 K and used from 24 measurements (the
room's table shows it as *Kept above setpoint*). It counts only once the setpoint has stood for
45 minutes, and not while the thermostat has none (missing, or its own window mode), so the start of a setback stays above the lowered setpoint, and a room falling back from a short peak (a shower, the sun) ends where it was, so
neither counts. When the thermostat sees the window itself and goes off or to a frost
setpoint, the setpoint before counts. A room without a thermostat (a stairwell with only a
temperature sensor), or one whose thermostat has been off or below 10 °C for 3 hours (a guest
room kept at frost and heated by its neighbours; its offset to the frost setpoint is not learnt),
counts from how warm it usually is instead of a setpoint: the lower quartile
over the last 7 days of one measurement an hour outside the night and without an open window,
used from 24 measurements, learnt only while a room in the house is heated at 10 °C or more (or the
house has no thermostats; one thermostat of a room is enough), so not on a holiday or a summer with
them all off or at frost, which keeps the level learnt before (its 7 days count heated time only) (the room's table shows it as *Usual temperature*, until then how many
measurements it has; attribute `typical_level`), and its fall must reach a new
low at least twice within the 15 minutes (a sensor that reads in whole degrees steps 1 K at once
while the room only crept across it, or flaps across that step). Without the outdoor
temperature (the last one counts for an hour, for this check only) or the setpoint (or that
level) nothing is detected. A window opened during a setback is seen only once the room is 1 K below the
lowered setpoint (plus how much warmer it is kept, once that setpoint has stood 45 minutes), and a window left open long counts as closed again once the room stops
falling.

### Cold snap

Off by default (*Cold snap* switch on the Settings page; it costs some of the saving). While a cold
spell is on, the night setback is held back to at most the *Cold snap setback* (K, 0 keeps the day
temperature), and the away periods, weekly or presence, are not lowered more than that below the day
temperature. A cold spell is on when the weather forecast has a temperature at or below the *Cold snap
temperature* within the next 24 hours, or the outdoor temperature is there now; a forecast older than
three hours is not used. It ends only when the coldest reading is a degree above the limit, so it does
not switch back and forth. A holiday is not changed, and no early stop runs during a cold spell.
The night's plan shows `cap_reason` (`cold_snap` when the cold spell is the lowest cap) and `cold_setback`.
A night that is already running keeps its depth. The setback is still learnt from the nights as they were.

## The history in a spreadsheet

**Export history (CSV)** (a button on the device; also on the Settings page, Advanced; administrators only) writes what
Degree Dealer has stored to two CSV files: a row per day for up to about three years (heat, cost, estimated saving and
temperatures) and a row per recorded night. A notification shows links to download them, valid for an hour. The files are
also in `degree_dealer_history` in the Home Assistant folder; the 5 newest exports are kept. What every column means, how
to open the files and an example with the saving per month: [docs/history-csv.md](docs/history-csv.md).

## AI assistants

An AI conversation agent in Assist can answer questions about the heating (why a room is cold, when the night setback
ends, what it saved). Tick **Degree Dealer** under the agent's *Control Home Assistant* APIs. These read-only tools only read. A second API, **Degree Dealer (may make changes)**, is ticked separately and can change only the house mode and one room's boost; see [docs/ai-tools.md](docs/ai-tools.md).
The setup, the example questions and the privacy note are in [docs/ai-tools.md](docs/ai-tools.md).

## Support

When a room does not get warm or a night goes wrong, an administrator can press **Export debug file** (a diagnostic
button on the device; also on the Settings page, Advanced). It writes `degree_dealer_debug/degree_dealer_<entry>_<time>.json.gz`
in the Home Assistant folder (the 5 newest of each entry are kept, and they are removed with the entry) and shows a
notification with a download link, valid for an hour, signed with the session of who pressed (Home Assistant shows a
notification to every user, so anyone who sees it can use the link; pressed by an automation, the notification names
the file only). The file holds what *Download diagnostics* gives (the settings, the latest calculation, what has been learnt) and
the last 3 days of recorded history of the rooms' thermostats, temperatures, valves, humidity and windows, the
heating plant's sensors, the weather and Degree Dealer's own room thermostats and house sensors; of the attributes only the
setpoints, the measured temperature and the heating action are kept. Room names are replaced by room_1, room_2 …, also in
entity ids, and motion and presence sensors and the extra heat sources are left out. The thermostats and windows over the days can still show when
somebody was at home: look through the file before you share it.

To report a problem, use the link to a new GitHub issue that the same notification shows, or open the [issue form](https://github.com/dezito/Degree-Dealer-Integration/issues/new?template=bug_report.yml) directly. The form opens with the Degree Dealer version, the Home Assistant version and the heat source type filled in. The link contains nothing else, and the integration sends nothing: you attach the debug file yourself, in the field *Debug file*.

GitHub issues are public for everyone, so look through the file first. The file is gzipped JSON. If it holds something you do not want to share, you can edit it: unpack the `.json.gz` with 7-Zip or a similar program to a `.json` file, open that in a text editor, remove or change what you do not want to share, save it, zip it and attach the zip instead. If you leave the file out, say why in the form. Room names are replaced by room_1, room_2 …, but names that are not a room's own are not: a thermostat named after a person, or a town in a weather entity, can still show in the file.

Degree Dealer is free and open source. If it saves you money or time, you can [buy me a coffee](https://buymeacoffee.com/dezito) to support further development. It is entirely optional: bug reports, feedback and stars on GitHub help just as much.

<a href="https://buymeacoffee.com/dezito" target="_blank"><img src="https://cdn.buymeacoffee.com/buttons/v2/default-yellow.png" alt="Buy Me A Coffee" height="50"></a>

## License

GPL-3.0, see [LICENSE](LICENSE).
