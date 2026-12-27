# Degree Dealer for Home Assistant

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz/docs/faq/custom_repositories/)
[![GitHub Release](https://img.shields.io/github/v/release/dezito/Degree-Dealer-Integration)](https://github.com/dezito/Degree-Dealer-Integration/releases)
[![Downloads](https://img.shields.io/github/downloads/dezito/Degree-Dealer-Integration/total)](https://github.com/dezito/Degree-Dealer-Integration/releases)
[![License](https://img.shields.io/github/license/dezito/Degree-Dealer-Integration)](LICENSE)
[![Buy Me A Coffee](https://img.shields.io/badge/Buy%20Me%20A%20Coffee-support-FFDD00?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/dezito)

District heating optimisation that only deals out the degrees that pay off.

Degree Dealer aims to get as much heat as possible out of every litre of district heating water:

- **Low return temperature**: keeps the supply temperature as low as the house allows, so the
  water goes back to the utility cold.
- **No overshoot**: brings rooms back up to temperature gradually and on time, instead of opening
  every radiator valve at once.
- **Setback only when it pays**: night setbacks are advised only when the predicted saving beats
  the cost of recovering (return temperature tariff, comfort and the lowest room temperature).

> Status: measures, learns and advises, and can control the thermostats (off until you turn it on,
> see [Controlling the thermostats](#controlling-the-thermostats)). It never writes to the heating
> controller: the supply and return limit are advice. See [docs/design.md](docs/design.md).

## Setup

Add **Degree Dealer** under *Settings → Devices & services*. The flow asks for:

1. **Heating plant**: supply and return temperature (every temperature sensor, also a room's, is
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
   temperature sensors, valve demand sensors, windows/doors, motion/presence and humidity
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
   is higher; with neither, no setback is advised.
4. **Economy and setback**: heat price, return temperature tariff, night window, lowest room
   temperature, largest setback, the minimum saving and the setpoint margin (how far below its
   setpoint a room still counts as having reached it). The heat loss coefficient can be set by
   hand when there is no meter data. Optional for the dashboard's year: the aconto per month and
   the fixed charges per year (subscription, power charge) it covers; with both (and a usable
   return tariff) the dashboard shows the expected settlement.
5. **Thermostat control**: heating up after the night in steps or at once, the room regulation, a
   presence entity and the temperatures while away and on holiday. Each room's page has whether its
   thermostats are controlled and an optional weekly schedule. Nothing is written until the
   *Control thermostats* switch is on.
6. **Dashboard**: whether to add the Degree Dealer dashboard to the sidebar.

Everything can be changed later under *Configure*.

## Learning from the history

The first time, Degree Dealer learns from Home Assistant's recorder as far back as it has data,
in the background:

- **Long-term statistics** (kept forever for sensors with a state class): daily means of the
  room temperature sensors and the outdoor sensor and the daily meter reading, for the days
  before the recorded states. They feed the heat loss coefficient.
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

- **Overview**: status (indoor temperature, the recommendation (supply or return limit) with the
  reason, heat demand, return above target, cooling, tonight's setback, boxes that sum up tonight
  and the advice, this year's return against the tariff's penalty temperature with the year's
  heat, its cost, the whole year expected and, with an aconto in the settings, the expected
  settlement, and a graph of the return by month), what looks wrong with the radiators and
  thermostats with suggested changes to the weekly schedule, a graph of the last 4 days (outdoor, indoor,
  supply, return, the recommendation, the controller's value, heat demand and the night
  windows), the night setback (the night's plan, the nights tried per depth, last night, and
  every depth's saving, tariff cost and net result) with the *Try setbacks* switch, a graph of
  last night and tonight (the indoor temperature against the plan's predicted curve) and a table
  of the last 14 nights (setback, lowest temperature, when the house was warm again, return rise,
  used), and the house model (with the heat per degree day, also by month against last year, and a graph of the heat per day of the
  last 30 days the model check uses, measured against predicted), and the thermostat control (the
  *Control thermostats* switch, the house mode and the holiday's end).
- **Rooms**: the mould risk with advice and whether airing dries a humid room now, and one section per area with temperature, setpoint,
  how much warmer than its setpoint it is kept, its usual temperature (a room without a
  thermostat or kept unheated, with how far it has come), valve demand, window/door (also open by
  a temperature drop), in use, humidity, the humidity at the coldest surface and the lowest
  temperature without mould tonight, time constant, fast drop, slow time constant and heat-up
  rate, what its learning measures or waits for, whether it counts for the advice, a graph of its last 3 days (temperature, setpoints,
  valves, humidity) and the room's own entities. A controlled room also has its target, day and
  reduced temperature.

- **Settings**: almost everything under *Configure*, to change right there (administrators only,
  except the house mode, the holiday's end and each room's day and reduced temperature). Only
  the choice of rooms and sensors and the dashboard option itself are left under *Configure*.

Every section has a *Read more* explaining what is shown. The dashboard follows the rooms when
you change them. You can edit it in the UI; your copy is then shown instead, until you delete it
in the raw configuration editor. A copy saved before Degree Dealer had its own cards raises a
repair that tells you how to get the new dashboard. The cards are also in the card picker for
your own dashboards (`custom:degree-dealer-chart-card`, `-status-card`, `-markdown-card`,
`-heading-card`); the chart card has the dashboard's graphs as presets (`preset: house`,
`heat_per_day`, `room` with `thermostat:` and optional `valve:` and `humidity:`, `year_return`),
with your own supply, return and outdoor sensors as options.

## Sensors

| Sensor | What it shows |
|---|---|
| Indoor temperature | Mean of the rooms; attributes per room (temperature, setpoint, valve demand, window, occupied, humidity, `surface_humidity` now and `surface_humidity_mean` over about a day at the coldest surface, `mould_risk`, `mould_min_temperature` for the coming night) |
| Heat demand | Valve demand of the most demanding room |
| Recommended supply temperature | Supply control: advised supply; attributes `action` (raise/lower/hold), `reason`, `current`, `key_room` |
| Recommended return limit | Return limit control: advised return limit; same attributes |
| Cooling (supply - return) | Supply minus return temperature |
| Return above target | The year's return minus the tariff's penalty temperature (attribute `basis`: `annual`, with `annual_return`, `penalty_temperature` and `year_kwh`), or the measured return minus the expected/target return (`measured`). Attributes for the year's money (all none while what they need is missing, never 0): `year_heat_cost` (`year_kwh` × the heat price), `year_tariff_cost` (the tariff's charge for the year's return so far over `year_kwh`, negative for a bonus; none without a usable tariff), `year_projected_kwh` (the heat to date plus the rest of the calendar year from the day after the meter's newest day, predicted by the heat loss model in use from last year's daily outdoor and indoor means (and sun, with the fit with the sun) of the same dates; only when they cover at least 90 % of the days left), `year_projected_cost` (that heat × the heat price, the tariff charge at the year's return now and the fixed charges; none without a usable tariff), and with an aconto: `aconto_paid` (the months begun this year), `aconto_year` and, only with the fixed charges set too, `settlement` (the year's aconto minus `year_projected_cost`: positive is money back). Without a return tariff sensor there is no expected cost or settlement. Attribute `months`: the last 24 months with data (`month`, `return`, `year_return` year to date, `kwh`), the return measured by the plant's return sensor, each day weighted by its heat (not the utility's volume weighting) |
| Heat loss coefficient | UA in W/K, learnt from daily meter data against indoor-outdoor temperature; outlier days are left out (`days_rejected`). Attribute `energy_check`: each of the last 30 days the fit uses (below 12 °C) predicted with the fit of the days before it only, against the meter (mean predicted and measured kWh per day, mean error, and the mean and median absolute error of one day; the dashboard shows the median). It checks the learnt coefficient, also when one is set by hand. Attribute `sun`: the fit with the sun (coefficient, `sun_gain`: m² of window facing the sun as a whole, or kWh of heat per kWh of solar power when `sun_kind` is `power`, base load, days, R², `in_use`); `energy_check.sun` compares it with the fit without the sun on the same days, and once it predicted at least 20 days better the coefficient is the one with the sun (`source` `learnt_sun`). Attribute `energy_days`: those days one by one (`date`, `measured` and `predicted` kWh, oldest first; of the fit in use), and `kwh_per_degree_day`: the coefficient in use × 24 h ÷ 1000, the heat a day one degree colder outside costs |
| Cooling time constant | How slowly the house cools down (learnt at night while the setpoint is below the room temperature and the valves are closed; a measurement in which the room warms up is dropped); attributes `fast_drop`, `fast_time_constant` and `slow_time_constant` for the two stages of cooling (the night setback cools the house with them once the model check shows they predict better, see `cooling_model`) |
| Heat-up rate | How fast the house heats up again after a night setback (K/h), for the coming night: the lower quartile of the last five nights' recoveries within 30 days, once three nights are measured, at the night's outdoor temperature; 1 K/h until then. Once three of those nights had a dead time (from the start of heating until the house rises) and the others were warm again within the time those give, the rate after it, and `recovery_start` allows for the dead time plus 20 minutes instead of 30 minutes. Attributes `learnt`, `learnt_rate` and `learnt_outdoor` (the rate learnt and the mean outdoor temperature of its nights), `night_outdoor`, `slope` (K/h per K outdoor) with `slope_source` (`nights`: once the dead time is learnt, fitted to the rates after it of six nights within 30 days over at least 3 K, faster only within the outdoor temperatures measured, by at most a quarter and only with a forecast; `time_constant`: 1 ÷ the cooling time constant, at most 0.1, only for a colder night), `limit` (the last limit that applied to tonight's rate: `slope` the slope at its limit of ±0.1, `measured` the outdoor temperatures measured, `faster` at most a quarter faster, `forecast` no forecast, `range` the rate's limits of 0.05-3 K/h; shown on the dashboard's row), `dead_time` (h) |
| Night setback | Setback in K for the coming night (in a house in °F shown in °F, as the two other differences, when the entity is created or Home Assistant updates the units of a changed unit system; one created before keeps K until °F is chosen in its settings, else an automation in °F must scale it by 1.8; the attributes stay in K and °C, and the dashboard's night setback section shows them in the setback's unit) (0 = not worth it), fixed an hour before the night and kept until it ends; unknown in a night that has no fixed setback. Attributes `mode` (`test`, `advice`, `preview` before it is fixed, or none in a night without a fixed setback), `recovery_start` (when to go back to the day setpoint), `model_best`, `depth_cap`, `test_nights`, `return_rise`, `last_night`, `plan_curve` (the room temperature the plan predicts for tonight, `[time, °C]` every 30 minutes over the night; the preview's while the night is not fixed), `last_night_curve` (the one predicted for the last finished night, kept with that night only), `nights` (the last 14 nights recorded, newest first: `date`, the night window `start`/`end`, `depth` the thermostats really had, the plan's predicted `planned` depth and its `mode`, `lowest`, mean `outdoor`, `recovery_start`, `comfort_at`, `comfort_reached`, `return_rise`, `valid` and the `invalid` reason; none for a value not measured), `model_check` (shadow mode, it only chooses `cooling_model`: what the plans predicted for the last nights, against what they measured: how far the house cooled from where it started, saving in kWh, heat-up time and the forecast's outdoor temperature, each with the mean predicted and measured value, mean error and mean absolute error; only nights whose setpoints went as deep and whose heating started as planned; `two_stage`: on the same nights that started within 0.3 K of the house's usual start against comfort (the median of the last nights), the mean absolute error of the drop and of the degree hours below the night's start with the two stages of cooling and with the single time constant (only the room temperature is measured, not the heat), `distinct_nights` (those whose two predictions differed), `better` once at least three distinct nights show the two stages predicted the drop better, by 0.05 K to switch to them, and the degree hours at least as well, and `newest_night`; the plan uses them only while that night is at most 30 days old), `cooling_model` (`single`: the cooling time constant; `two_stage`: the fast drop, scaled by the night's indoor-outdoor difference, and then the slow time constant, used once `better`, with only the slow stage's degree hours as saving; the other model is worked out alongside and both are stored with the night's plan) with `two_stage_learnt`, `outdoor_temperature` with `outdoor_source` (the outdoor temperature the night is worked out with; `forecast`: the outdoor temperature now plus the weather entity's hourly forecast change from now to the night, or to the rest of it during the night; `current`: the outdoor temperature now, used without a forecast that is at most three hours old and covers three quarters of the night. Until this version `outdoor_temperature` was always the outdoor temperature now), `min_room_temperature` with `mould_raised`, `mould_room` and `mould_no_outdoor` (the lowest room temperature the setback keeps: the setting, raised where a room's coldest surface would grow mould, see *Mould risk*; without the night's outdoor temperature it is comfort, so no setback, and `mould_no_outdoor` is true), and saving, tariff cost and net per depth |
| Mould risk | Relative humidity (%) at the coldest surface (an outer corner) of the most humid room, as a mean over about a day: the room's water vapour at outdoor + factor × (room − outdoor), the factor being the *Temperature factor of the coldest surface* setting (0.7, the building code minimum). Attributes `level` (`ok` below 70 %, `elevated`, `high` from 80 %, where mould can grow), `room`, `night_min_temperature` and `night_min_room` (the lowest room temperature for the coming night of the room with the least to spare, and that room: the lowest at which the day's mean at its coldest surface, with the night in it, stays below 80 % and the night itself below 90 %, at the night's forecast outdoor temperature, else 3 °C below the colder of the evening's and the day's mean; only heated rooms with a humidity sensor and a thermostat count (one whose thermostat does not answer counts as at comfort), and until six hours of readings the reading now is used), `min_room_temperature` (what the night setback uses: the setting, raised for mould). Needs a humidity sensor in the room and six hours of readings |
| Heating problems | How many faults are found now. Attributes `problems` (`kind`: `cold_radiator`, `leaking_valve`, `no_progress`, `slower`, `offline`, `silent` or `battery`, with `room`, `entity_id` and `percent`), `airing` (the humid rooms, and whether the outdoor air is dry enough to help) and `suggestions` (changes by hand the weekly schedule could make). See *Faults and hints* |
| Days learnt | Number of days with recorded data; attributes about learning from the history |
| Learn from history (button) | Start over from the recorder history (administrators only, and automations that run by themselves). A room's *Usual temperature* that the history has too few heated hours for (a holiday or summer longer than the recorder keeps) is kept from before |
| Try setbacks (switch) | Try 1, 2 and 3 K, three nights each, so the setback is learnt from real nights; then the model picks again. A test must leave two hours to cool before heating starts, and until the heat-up rate is learnt the setback is at most 1 K (also the model's pick) Only administrators (and automations that run by themselves) can switch it. |
| Settings (numbers, times, selects and switches) | Almost everything under *Configure* as entities, for administrators: the night's times, the setback's limits, prices, the plant's limits and mode, the presence entity, and per room its schedule, whether its thermostats are controlled and whether it is kept out of the advice. It is the same value in both places. A change applies at once; a night already fixed keeps its plan; if the night's times change while it runs, its heat-up moves with them |

## Controlling the thermostats

Degree Dealer can be the one that sets your thermostats: weekly schedule, night setback, away and
holiday, open windows and room regulation. It works with any thermostat that is a `climate` entity
with a target temperature.

1. Under *Configure*, choose which rooms it controls (all with a thermostat from the start) and, if
   you want, a weekly schedule for each: a *Schedule* helper. On is the day temperature, or the
   block's own (additional data `temperature: 22`); off is the reduced temperature.
2. Turn off your own automations for those thermostats, and the schedule in the thermostats' own
   app: two controllers would work against each other. Degree Dealer cannot see that for you.
3. Check each room's day temperature. The first one is taken from the thermostats' setpoint.
4. Turn on *Control thermostats* (administrators only, and automations that run by themselves).

Turned off again, or when the integration is removed, the thermostats get the day temperature.
Disabling the integration leaves them as they are, so turn the switch off first. A thermostat that
is offline at that moment, or fails, gets it when it is back within a day, unless somebody has set it meanwhile.

| Entity | What it does |
|---|---|
| Control thermostats (switch) | Off: nothing is written, the rooms' climate entities only show what the plan would be |
| *Room* (climate) | The room's target. A change holds until the plan's next change; the preset *Plan* goes back at once. Off sets the thermostats to 7 °C. Attributes `controlling`, `reason`, `offset` (what the regulation adds) and `sent` |
| *Room* day temperature, reduced temperature (numbers) | The reduced one only with a weekly schedule |
| House mode (select) | *Automatic* follows the presence entity (away after 30 minutes with nobody home), *Home*, *Away*, *Holiday* |
| Holiday ends (date and time) | Heating starts early enough, by the learnt heat-up rate, for the house to be warm then |
| Away temperature, holiday temperature (numbers), heating up after the night (select), room regulation (switch) | The settings of the same name under *Configure*, for administrators; a change applies at once |

- **Night**: the setback of the night plan below what the room's day ended with, from the start of
  the night to `recovery_start`; then up again at once or 0.5 K at a time, the next step when the room
  is within 0.2 K or after 30 minutes. In steps the valves do not all open fully, which keeps the
  return low. The weekly schedule waits until the night is over. A night without a fixed setback has none.
- **By hand**: a temperature changed at a thermostat holds until the plan's next change; in the night,
  until the night ends. A setpoint below 10 °C at a thermostat is its own window mode or frost
  protection and is left alone, and so is a thermostat that is switched off.
- **Room regulation**: a thermostat measures at the radiator. In a room with a temperature sensor of
  its own the setpoint is moved by up to 3 K until that sensor reaches the target. The learning uses
  the target, never the moved setpoint.
- **Schedule blocks** give heat from their start: begin a block earlier for a room that must be warm by a certain time.
- **After the night** a room goes back to what it had in the evening, and the schedule takes over when the
  night ends. If a room is to stay reduced in the morning, that heat-up is wasted: end its evening block
  before the night starts.
- **Few writes**: a planned change is sent at once, the regulation at most every 15 minutes and only
  for a clear change. A setpoint the thermostat does not show is sent three times, then a repair names
  the thermostat and it is tried once an hour.

## Faults and hints

These work without the *Control thermostats* switch, except the suggested schedule changes. All but
*no progress* also raise a repair, which goes away by itself.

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
- **Slower heat-up**: the median of the last 14 days is at least 25 % lower than in the 45 days before, at
  about the same outdoor temperature and heated up in the same way, with six heat-ups in each.
- **Thermostat**: no answer for an hour, nothing reported for a day, or a battery entity on its device below 20 %.
- **Extra heat**: 0.6 K in 15 minutes with a closed valve (a stove, the sun) or 8 percentage points more
  humidity (a shower) pauses the room's learning and regulation, until an hour after the room last got
  warmer, at most a day.
- **Airing**: for a room at 60 % humidity or more, or close to a mould risk, whether the outdoor air holds
  at least 2 g/m³ less water. Needs a weather entity with humidity.
- **Weekly schedule**: the same temperature set by hand at about the same time on three dates in three
  weeks, outside the night, is suggested as a change. Degree Dealer never changes the schedule.

## Using the night setback

With *Control thermostats* on, Degree Dealer applies the setback and this section is not needed.
Otherwise let your own automation apply it: at the
start of the night set the night setpoint to the day setpoint minus the *Night setback*
sensor, and go back to the day setpoint at its `recovery_start` attribute (or at the end of
the night when there is none). When the sensor is unknown, keep your own setback. For example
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
house was warm again at the end of the night (within the setpoint margin of where it started, or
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
opened briefly as someone passes does not leave its room out. Also without a window sensor, a room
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

## Support

Degree Dealer is free and open source. If it saves you money or time, you can [buy me a coffee](https://buymeacoffee.com/dezito) to support further development. It is entirely optional: bug reports, feedback and stars on GitHub help just as much.

<a href="https://buymeacoffee.com/dezito" target="_blank"><img src="https://cdn.buymeacoffee.com/buttons/v2/default-yellow.png" alt="Buy Me A Coffee" height="50"></a>

## License

GPL-3.0, see [LICENSE](LICENSE).
