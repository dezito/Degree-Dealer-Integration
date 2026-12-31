# Degree Dealer design

## Core idea

High return temperature and room overshoot share one cause: the supply water is
hotter than the house needs. When thermostatic valves open, hot water rushes
through the radiators and comes back warm, and the room overshoots because the
valve reacts too late.

Degree Dealer lets the heating controller supply the lowest supply temperature
that still keeps every room warm, so the thermostats stay mostly open. The
thermostats only act as per-room limiters.

The thermostat control, the weekly plan and the setback economics do not depend on district heating: see *Heat sources*.

## Heat sources

`heat_source` (`const.HEAT_SOURCES`) is `district_heating` (the default, also for entries without the option), `gas_boiler`,
`heat_pump` or `boiler`. `const.source_options` gives the options the calculation sees, and is the only place that leaves
out what a source does not have: the stored options are never changed, so a wrong choice can be undone.

- Only district heating needs supply and return sensors, and only it has a return tariff and an expected return. A source
  without a tariff charges nothing for the return; district heating with an unknown tariff still advises no setback.
- `heat_per_unit` (kWh of heat per unit on the meter) turns m³, litres, kg or kWh of power into heat (`meters.energy_factor`),
  and `const.heat_price` is `fuel_price` divided by it. The learner stores heat, with the factor used
  (`HouseLearner.meter_factor`); a new factor rescales the days of the
  same meter. Unset, the factor is 1 and a fuel meter is not read: no guess may enlarge the heat. Another source clears both.
- `RECOVERY_LOSS`: the heat put back after a setback is made less efficiently (a boiler that condenses less, a heat pump with a
  hotter supply), and that share of it is charged as a cost. Estimates on the careful side, not measured.
- The control mode `return` is district heating's: for gas and heat pumps it is read as `supply`, for a boiler as `none`.

## Inputs

| Source | Data | Rate |
|---|---|---|
| Heating controller (ECL Modbus) | Supply/return sensors, outdoor temperature, supply reference, valve position; writable: curve slope, min/max supply, return limit, comfort/saving offset, mode | ~30 s, local |
| Thermostats (Tado X via Matter) | Room temperature, setpoint, heating action | Local |
| Thermostats (Tado cloud) | Valve demand (heating power), windows, presence, mould risk | Cloud, quota limited, read only |
| Meter data (Dansk Fjernvarme) | Energy per day (statistic), supply, return, expected return, motivation tariff on the year's return | Daily, synced once a day |
| Forecasts | Outdoor temperature (used: the weather entity's hourly forecast for the night setback), solar irradiance (not yet) | Hourly |
| Presence | Home/away | Events |

## Modules

### 1. Valve-led supply temperature (highest value)

A slow loop (15-30 min) looks at valve demand in the most demanding room
(optionally the second highest, so one bathroom does not rule the house).

- Target: the most demanding valve is 70-90 % open.
- All valves below ~50 %: lower supply 0.5-1 K.
- A room at 100 % and below setpoint for a while: raise supply.
- Written to the controller as a dynamic max supply cap or parallel shift; the
  weather curve stays underneath as a safety net.
- Solar forecast lowers supply ahead of sunny afternoons.

### 2. Return temperature guard

- Set the controller's return limit dynamically, e.g. to the utility's expected
  return minus a margin. The controller handles the fast loop.
- The utility's return and cooling figures (per day, and the year's return the tariff is
  settled on) are the ground truth for which strategies worked.

### 3. No overshoot on recovery

- Optimum start: learn each room's heat-up rate (by supply and outdoor
  temperature) and start exactly early enough to reach the target on time.
- Cap supply during recovery and stagger rooms so not every valve opens fully
  at once.
- Disable thermostat and controller boost.

### 4. Setbacks only when they pay

Physically a setback always saves some energy: heat loss scales with the
indoor-outdoor difference, and recovery only puts back what the house released.
The question is whether that saving beats the side effects.

```
saving = UA * sum(T_comfort - T_indoor_predicted) * dt * heat_price
cost   = extra return tariff caused by the recovery (see below)
       + comfort / mould penalty (min. 16-17 °C)
set back only if saving - cost > threshold
```

The outdoor temperature in the simulation is the outdoor value now plus the forecast's change
from now to the (rest of the) night (`model.night_outdoor`): the weather entity's hourly
forecast averaged over the night (`model.forecast_mean`, each hour weighted by the real time
it covers) minus its value for the hour now. The house model is learnt against the outdoor
value (sensor or the weather entity's current temperature, only while the entity has been
updated within `solar.WEATHER_STALE`, see below); a wall sensor often reads a few
K off the forecast's level, and that offset must not make the night look colder (a bigger
saving) than the model supports, so only the forecast's change is used. The forecast is read
with `weather.get_forecasts` at most every 30 minutes (30 s timeout; any error of the provider
is caught, the advice goes on). The plan is fixed with the forecast it has an hour before the
night. The forecast is converted to °C from the entity's `temperature_unit` (the house model
is in °C; a forecast in °F read as °C would scale the night's change). Without a weather entity
with an hourly forecast in a known temperature unit, with a forecast older than three
hours (a failed read keeps the last one until then), with no forecast value for now, or with
one that covers less than three quarters of the (rest of the) night, the current outdoor
temperature is used, as before. A colder night saves more, so a forecast that is missing or
partial must not stand in for the whole night. The night sensor shows which one it used
(`outdoor_source`), and the fixed plan stores it (`outdoor`, `outdoor_source`).

A weather entity that stopped keeps its last temperature, so without an outdoor sensor its
temperature counts only while the entity has been updated (`last_updated`) within
`solar.WEATHER_STALE`, 3 h, day and night: Met.no updates about hourly and a quiet night skips
one or two; a provider that answers with exactly the same values for three hours reads as
stopped. Its temperature is converted to °C from its `temperature_unit` (`weather_celsius`; a
weather entity can be set to °F, which read as °C would be a mild day); without a known unit it
is no outdoor temperature. The sensors (outdoor, supply, return, rooms, the expected return, the
controller's return limit and supply reference) are converted to °C from their
`unit_of_measurement` (`coordinator._celsius`; a room sensor in °F read as °C would be a hot
room), a thermostat's temperatures from Home Assistant's unit system when its state was
written (a climate entity gives them in it; `coordinator._climate_unit`): `HouseLearner.note_unit`
notes the unit at each update and as the configuration changes (`EVENT_CORE_CONFIG_UPDATE`,
dated at the event's `time_fired`), at most `UNIT_CHANGES_MAX` (10) changes. A change found by an
update (a unit system set in YAML and a restart, or one while Degree Dealer was not loaded) is
dated when the unit before was last seen (`unit_seen_at`): the thermostats set up before the
first update wrote their states in the new unit already (only states of the last update
interval before it are read in the new unit by a replay). And
`unit_at` gives the one of a state's `last_updated`, so a replay after the unit system changed
does not read the old states in the new unit, and a thermostat that has not written its state
since the change is still read in the old one. Before the first unit noted that one counts (a
change before Degree Dealer was installed is not known). A value without a unit is read as °C, as before units were
read. A unit that is no temperature (W, %, …) gives no value at all (`temperature_units.temperature_unit`: °C, °F and K
and their common spellings count, "C" as Celsius, "º" and "˚" as degree signs); a supply or return sensor has no
fallback (a repair), the outdoor sensor gives way to a weather entity, and the room sensor, supply reference and return
limit fall back as if they gave none. Degree Dealer's own temperatures are in °C (Home
Assistant shows its sensors in the system's unit). The three differences (the night's depth,
the cooling and the return above target) are in K with the device class `temperature_delta`,
which Home Assistant does not convert by itself: in a house in °F they are suggested in °F
(`DegreeDealerSensor.suggested_unit_of_measurement`, read each time: Home Assistant takes it when
the entity is registered and when it updates the units of a changed unit system), so an
automation's night setpoint = day setpoint − the setback works in the house's unit. An entity
registered before keeps K until °F is chosen in its settings; until then an automation in °F
must scale it by 1.8. Their
attributes stay in K and °C. The dashboard names the unit of the state it shows; its advice line
shows the current supply in the advice's unit, and its night setback section shows every
temperature and difference in the setback's unit (Jinja macros `dk` and `dc` in
`dashboard.SETBACK`, shared as `dashboard.UNITS` by the nights table and the year's return).
The other sections stay in °C and K. Without the outdoor value there is no
setback, and the learning that needs it pauses:
the rooms' cooling, their humidity, the window-drop check after an hour (a room without a
window contact is not watched for a fall), the day's and the night's outdoor mean. A day is a heat-loss day only
with its outdoor value in `MIN_DAY_SAMPLES` and 80 % of its samples
(`outdoor_samples`, `OUTDOOR_SHARE_MIN`; days of the statistics and of earlier versions have no
count), and a night has its outdoor mean only from 80 % of its length (`MAX_MISSING_SHARE`,
like its missing samples). The heat-up rate is learnt from all its nights, its reference
outdoor temperature only from those with one (`learnt_heat_up`).

The recorder gives the state an entity had at the start of a period the period's start as its
`last_updated` and `last_changed`. The replay reads the recorder a day at a time from midnight,
so a weather entity that stopped was fresh again for three hours after each midnight, a window
open since the evening opened at midnight and a motion sensor off since the evening saw motion
at midnight (a sun value that hangs only where the sun rises within the hour, as the stuck
rule waits for the sun to have been up). `history.carry_over` keeps the real times: a start state equal to the last state of
the day before (state and attributes) is that state. Only the start of the replay itself has no
day before; there the coverage of the means still catches a stopped entity, while the learning
that runs sample by sample (cooling, humidity, the window-drop check) can take its three hours
once. The replay test with the real recorder (`test_history.py`, a stopped weather entity)
pins this.

Return tariff (motivation tariff): the utility settles it on the year's return
temperature, weighted the utility's way (most weight by volume). Per K the year's return is
above the penalty temperature (the expected return), every kWh of the year costs the rate;
some utilities give a bonus per K below a bonus temperature. The values come from Dansk
Fjernvarme's *Motivation tariff* sensor (`annual_return_temp`, `penalty_temp`,
`forward_temp`, `motivation_penalty_dkk_per_kwh_per_k`, bonus fields,
`return_temp_basis: annual`). The tariff year is the calendar year, as Dansk Fjernvarme
reports it.

The recovery lifts the year's return by `rise * recovery_kWh / year_kWh`, times the volume
factor `(supply - return) / (supply - return - rise)`: while recovering the water cools
less, so each kWh takes more water. The cost is marginal: `year_kWh * penalty_rate *
overlap([r, r + lift], penalty, inf)`. With the lift wholly above the penalty temperature
that is the whole rise, `rate * rise * recovery_kWh * volume factor`. `year_kWh` is the heat
used so far this year (from the meter days, not future ones), smaller than the whole year,
so the lift above the penalty temperature is overestimated rather than underestimated.
Below a bonus temperature it is the other way round (a bigger year leaves more of the lift
below it), so while the year's return is below the bonus temperature the whole rise loses
bonus: `bonus_rate * rise * recovery_kWh * volume factor`. The two parts are taken on
different years and can count the same K·kWh twice, so their sum is capped at the whole rise
at the higher rate (what a stale tariff is charged).

Missing data must not make a setback look cheaper:
- The sensor is rewritten from Dansk Fjernvarme's cache every day, also when its sync fails,
  so its own time says nothing. The tariff is only used while the newest meter day is at
  most three days old (so it needs a meter with daily data, e.g. Dansk Fjernvarme's).
- A basis other than `annual`, an implausible temperature, a missing rate or a rate of 0, a supply
  temperature less than 5 K above the year's return, or a bonus that cannot be read or lies above the
  penalty temperature makes the tariff unusable.
- Without a usable tariff, or without this year's heat, the whole rise is charged at the
  highest rate known: the configured rate or the last tariff read, also when its data was
  too old (stored with its supply and year's return, so the volume factor is kept; kept by
  "Learn from history", forgotten when the tariff sensor is removed). A chosen but unusable tariff with neither is
  reported as missing data and no setback is advised.

Known limit: the year's return so far is not the settled value. Summer (circulation, high
return, much water per kWh) can lift the year's return later; early in the year a setback
can look free and end up charged. With several K below the penalty temperature this does
not matter; close to it, set the setback depth by hand.

- UA (W/K) is learnt from daily meter energy against degree days. With a Dansk
  Fjernvarme meter (any of its entities) the heat of each day comes from its daily
  energy statistic (`kmd_easy_energy:energy_<entry id>`, one value per local day, re-imported
  in full on every sync): the history reads it as far back as it goes, and the live
  coordinator reads the days since 1 January (at least the last 40) once an hour (Dansk
  Fjernvarme syncs once a day). A
  per-day sensor (not `total_increasing`, with a `date` attribute) is used only when there
  is no statistic: its date can belong to another day than its kWh. Otherwise the meter
  readings are diffed with the configured delay. A per-day meter is remembered, so its
  state is never diffed as a reading, and the history replay leaves its long-term state
  statistics out (also when it is found to be per-day only during the replay). A day of
  0 kWh is a missing day. Another meter drops the days of the old one; its statistic or
  the history learns them again. Days far off the first fit (median absolute deviation)
  are left out and the line is fitted again.
- The sun in the heat loss fit (`model.fit_heat_loss_sun`, `solar.py`): sunny days are often
  the cold, clear ones (in spring the mild ones), so the sun's heat through the windows bends
  a line of energy against degree days. Each 5 minute sample has the sunshine of the sensor
  chosen with the plant (`sun_entity_id`: solar power in W/kW, best the panels' DC input
  without a battery, or irradiance in W/m²), else that of a clear sky at the sun's elevation
  (Haurwitz, from Home Assistant's latitude and longitude) less what the weather entity's
  `cloud_coverage` takes away (Kasten and Czeplak). With the sun down it is 0 whatever the
  source says (an inverter that sleeps goes unavailable). By day a value that hangs is no sun
  known (`solar.stuck`): a sensor whose state has not changed (`last_changed`) for
  `SENSOR_STUCK` (1 h), or a weather entity not updated at all (`last_updated`) for
  `WEATHER_STALE` (3 h; the cloud cover alone may stay at 100 % all day), with the sun up at
  the start of that time, so 0 W kept through the night only counts an hour after sunrise. A
  real inverter changes within minutes: a week of December samples every 30 s never stood still
  for more than 10 minutes in daylight, at 0 to 11 W included. An inverter clipped at exactly
  the same value for an hour, or one that reads 0 W all day and never wakes, loses those
  samples, and the whole day's sun when they hold more than a tenth of its clear-sky sun (a
  December noon hour alone is about a fifth): that only takes days away from the fit. The
  replay's first state of each day is stamped at the day's start, so a value carried from the
  night counts as stuck there no sooner than live: an hour (weather: three hours) after
  sunrise. A day keeps its sun only with at
  least 200 samples of it whose clear-sky sun (`solar.clear_sky_sum` over the local day's
  5 minute samples, 23 or 25 hours on a clock change) holds at least 90 % of the day's: in
  December the nights alone are 204 samples of 0, and Home Assistant down over the daylight
  leaves samples absent rather than without a value, so a count of samples would let a day
  without the sun pass as a dull one. A gap is weighed by the sun it could have had (an
  inverter that wakes after sunrise misses little) and filled in from the rest of the day:
  the day's sun is the sum of its samples × the day's clear-sky sum ÷ that of the samples
  with a value, over 288 (a mean over 24 hours, so × 24 h is the day's sunshine also on a day
  of a clock change). Each day records its source (`cloud` or `sensor:<entity>`); a sample of
  another source starts the day's sun again, the fit only uses days of the source chosen now,
  and a day without a source (stored by the first version, judged by an earlier rule) is not
  used. The fit is energy = a × K + base - area × sunshine per day, with the same
  outlier pass; area is the window facing the sun as a whole in m² (with solar power: kWh of
  heat per kWh the panels produce). It needs 14 such days at least 2 K and 0.2 kWh/m² (kWh)
  apart, with a correlation of K and sunshine of at most 0.9 (days whose sun only follows the
  cold cannot split the two), and is refused for a negative area (a sun that costs heat) or
  one above 40. A curtailed inverter (export limit, full battery) reads too little sun; the
  check below finds that out. A higher UA makes a setback pay more, so the fit with the sun is in
  shadow mode until `model.energy_check` shows it predicted the meter better: on the last 30
  days with the sun, each from the days before it, against the fit without the sun on the
  same days, at least 20 days with a median absolute error 5 % smaller (strictly: two exact
  fits are not "better") and a mean absolute error not larger, and the newest of them at
  most 7 days before the newest day of the check (a weather entity that lost its cloud cover
  falls back). Then the UA is the one with the sun (`ua_source` `learnt_sun`). The check is
  worked out before the calculation of each update, and only a check of the very days of the
  fit proves it (`_energy_check_days` equals the days now): a check of another learner (before
  *Learn from history*) or of the days before a day closed in this update proves nothing.
  Days from the long-term statistics have no sun: *Learn from history* gives such a day the sun
  the live learner measured on it, so the fit with the sun is not lost; a day replayed from
  the recorded states judges its own sun.
  It is only a correction: the horizontal sunshine stands for the sun on the windows, whose
  share changes with the season.
- Cooling rate (time constant) is learnt from night-time room cooling, only while the
  setpoint is below the room temperature by more than the setpoint margin and the valve is
  closed: a room held at its setpoint is heated on and off and would look far better
  insulated than it is. An episode in which the room, after the first half hour, warms up
  more than 0.15 K above its lowest temperature so far (sun, people, a neighbouring room) is
  dropped as a whole. With a shallow setback (1 K) the room reaches its setpoint within a
  few hours, so only slowly cooling rooms give a sample: deeper setbacks are needed to learn
  the time constant well. A room cools in
  two stages: the radiator and the air at the thermostat fall within an hour or two
  (fast drop), then the walls and furniture cool over days (slow time constant). Each
  episode that starts when the valve is seen closing within the night window is recorded
  from that moment and split by `fit_cooling_curve` (an episode that starts otherwise: at
  the start of the night, after a window closes or after eight hours, has no fast stage
  and gives no curve); the slow time constant is only
  accepted after at least two hours of the slow stage, and a fast drop above 5 K is
  treated as a disturbance (draught, sun, moved thermostat).
  The setback simulation (`model.simulate_setback`) cools the house with the single time
  constant, or in two stages (the fast drop with its time constant, then the slow time
  constant) once all three are learnt and the model check showed on at least three checked
  nights that told the two apart (their drops 0.05 K or their degree hours 0.5 K·h apart, the
  night started within 0.3 K of the house's usual start against comfort, the median of the
  last nights: sensors and setpoints may differ for good) that the two stages predicted the drop better (by
  0.05 K to switch to them, not worse to stay) and the degree hours below the start at least as
  well (`nights.model_check`, `two_stage`), and only while the newest of those nights is at most
  30 days old (`nights.two_stage_in_use`): a plan that no longer sets back stores no prediction,
  so it goes back to the time constant and gathers new evidence. Only the room temperature is
  measured, so the check is on the curve's shape, not on heat; with two stages the saving row of
  the check therefore predicts less than it measures (the slow stage against the room's degree
  hours). The fast drop is learnt per K above outdoor
  (`RoomLearner.fast_drop_ratio`) and scaled by tonight's comfort − outdoor. The fast stage is
  the air and the radiators at the thermostats, not the envelope, so with two stages only the
  slow stage's degree hours count as saving (conservative: the ventilation's share of the fast
  stage is left out). The other model is worked out alongside (`setback_shadow`) and both
  predictions are stored with the night's plan, so the check compares them on the same nights.
  The return tariff takes the larger of the stored heat of the two models (UA × time constant ×
  drop against each stage's own). The medians of the rooms' fast and slow stages may come from
  different rooms, and a night is judged on the values of its evening.
- A room within the setpoint margin (default 0.3 K) below its setpoint has reached it;
  further below it is cold. The margin also ends heat-up; a cooling episode runs only while
  the room is more than the margin above its setpoint.
- Degree Dealer chooses both whether and how deep (up to the largest setback).

### The night plan and what each night did (`nights.py`)

The thermostat control (below) or, with it off, the owner's automation applies the setback. The
depth must not move during the night:

- The plan for a night is fixed once, in the hour before the night starts, and kept until
  the night ends (stored, so a restart keeps it). A night without a plan by its start gets
  none (the automation has applied its own value by then): the sensor is unknown. Before the
  plan is fixed the sensor shows what it would be if fixed now (`mode: preview`,
  `preview_mode`). "Learn from history" keeps the plan and the switch as they are when it
  ends, and the nights recorded live: the replay does not know a past night's plan, so its
  records are not judged for comfort and only fill in nights (by overlapping time) the live
  records lack. The night being recorded keeps its plan, and the live record when the replay
  has none.
- Depth: with *Try setbacks* on, the test depth (1, 2, 3 K) with the fewest valid nights,
  the shallowest first, until each has three (also when a setback saves less than the minimum
  or the model is still learning), step by step up (`nights.choose_test_depth`, user decision): a depth is
  tried only once a night at the one below was warm again in time, or, its mornings not judged, it had
  its three nights without a cold morning; nothing deeper above a depth that kept missing comfort by the
  model's own rule (`_kept_missing`, shared with `comfort_cap`: cold in at least half of two or more judged
  nights; user decision, so one cold morning among many warm ones does not stop the tests), nor, once the return
  rise is learnt, from the first depth whose model net is negative. Half-degree tests would not tell
  more than the night-to-night noise. The tests only teach the model: it picks the night's depth
  itself in half degrees (not capped at the first test limit), and `comfort_cap` steps back half a
  degree below a depth that kept missing comfort. A test depth must leave the house two hours to cool before
  heating starts; a deeper one is skipped. *Try setbacks* turns itself off (user decision) when a night is
  recorded and nothing is left to try within the largest setback, the configured lowest room temperature and, with
  the control on, the weekly plan's night temperature (each night of the coming week with its own cap and its evening's
  comfort, as `_later_nights` shifts it; the deepest counts) (`nights.finished_tests`: `choose_test_depth`
  with that cap after `comfort_cap` and no money limit gives none), with a persistent notification. Limits that
  change from night to night (mould, a cold spell, the forecast, a depth that loses money or that the night is too
  short to heat up from, a heat-up rate not learnt yet) do not count, so the tests never end while one could still
  run; in a house where one of them always holds, the switch stays on. It is checked only when a night is recorded,
  so the owner can turn it on again; a test already fixed for tonight is kept. Until the heat-up rate is learnt from the nights
  (below) the start time rests on the 1 K/h default, so the cap is 1 K for a test night and the model's pick alike. Otherwise the most profitable depth that is within the cap and
  still saves the minimum on its own (not the model's best cut down), else 0. The cap is the
  largest setback and the lowest room temperature (for the mean comfort, in half degrees;
  raised for mould, see Rooms), lowered below a depth that kept missing comfort. The half
  degrees are rounded down (`nights._half_degrees`), so a limit is never passed by a
  rounding: only the smoothed comfort is rounded to 0.01 K first (20.9999 °C still allows
  3 K above 18 °C), not the lowest room temperature (a mould limit of 18.004 °C allows 2.5 K
  below 21 °C) nor the depth the night has time to heat up from. A room's mould limit is put
  in house terms from that same rounded comfort, so the rounding gives no room more to spare.
- `recovery_start` = night end − depth ÷ heat-up rate − 30 minutes, or, once the heating's
  dead time is learnt, night end − depth ÷ the rate after it − the dead time − 20 minutes
  (`model.recovery_lead`), on real time (a night with
  a clock change is an hour shorter or longer): early enough for a room that cooled all the
  way to the night setpoint, whatever the cooling time constant. A setback that cannot be
  recovered within the night becomes 0 (and is no option in the economics). The setback economics use the same start
  (`model.recovery_offset`): the simulated house cools until then and heats at the heat-up
  rate until it is at comfort (after holding for the dead time, when one is learnt), so a
  slowly cooling house saves less than a just-in-time recovery would suggest. The automation
  goes back to the day setpoint then.
- That is with **Preheat** on, or without **Control thermostats** (the owner's automation). With the control on
  and Preheat off (Preheat's default) the night heats up after its end instead (user
  decision, `coordinator._heat_after`): `recovery_start` is the night's end, and the plan's `warm_at` (also on the sensor) is when a room
  that cooled the whole depth is warm again, `model.heat_up_hours` (the depth ÷ the rate plus the same lead)
  after it, at most until the weekly plan's next change (then `heat_cut`, and the plan's `rate_learnt` is
  false); `heat_after` says which. The setback lasts until then everywhere: the economics simulate the cool
  morning and its heat-up (`model.setback_hours`, `heat_after_until`), with the lower heat loss after the night
  a saving only until sunrise (`saving_after`, `coordinator._morning`: the sun warms the house from then on, and
  without the location none of it is; `savings.py` counts the measured kelvin below the day temperature of the
  whole cool morning by its own rules, as for any heat-up, so the two differ by design), the mould limit counts the heat-up of the deepest setback
  allowed after the night, the record measures and judges the night until `warm_at` (`nights._until`; its
  outdoor temperature is still the night's own) and is watched three hours after it; a cut heat-up is not measured
  beyond the cut, and a window opened after the night's end leaves the morning `unjudged` (no comfort verdict, no
  heat-up rate, out of the model check) instead of making the night invalid (from the night's end: the night had
  cooled by then, and airing on waking is common). The weekly plan's change is checked again on every update
  (`nights.cut_heat_up`: the night moved, the plan edited in the morning), for the plan, the ended night's and
  its record. Nights heated up after their end ran in the morning (the sun, people up), not like a heat-up within
  the night: with the control off or
  Preheat on, `learnt_heat_up` and `heat_up_rate_at` leave them out; their predicted saving leaves the morning
  after sunrise out, so the model check does not compare it with the degree hours. The learning counts the
  heat-up as night (`HouseLearner.heating_after`), and the control keeps the night (its recovery in steps, the
  mould floor, the plant's recovery) until `warm_at` or until the weekly plan gives something else
  (`controller.heating_after`; the coordinator keeps the ended night's plan in `data.heat_after`, stored as the
  learner's `heat_after_plan`, so a restart in the heat-up goes on with it). The history replay has no plans: it
  records nights until their end as before, and learns a past heat-up after the night as day (rare: the first
  start or the button; a window on waking makes such a replayed night invalid). A setback whose heat-up would take longer than
  `HEAT_AFTER_MAX_HOURS` (8 h) after the night is no option, also for a test. Switching Preheat before the night
  plans it anew; a running night keeps its plan.

Every night is recorded (live and in the history replay, through `learn()`), from the
night's start to three hours after its end (heated up after the night: after `warm_at`; the tail is real
time from the night's end, a wall-clock shift at a clock change is accepted): the setback the thermostats really had (comfort
− the lowest setpoint before the recovery), the lowest room temperature, when the setpoints
went back up by at least 0.5 K (recovery start; the mean, or the median of the rooms with
the mean up at least 0.25 K, so a heat-up in steps counts once most rooms went up), when the room was back within the setpoint
margin of its temperature at the start (but not above comfort), the mean outdoor temperature
and the return rise (peak after the recovery start − mean before it). A record only starts
within 30 minutes of the night start, while the house is still at its day temperature. A
window or door opened before the house is warm again (until 15 minutes after the night end, heated up
after the night: until 15 minutes after `warm_at`, where one after the end only leaves the morning unjudged;
it counts as open once it has been open for 3 minutes, see the rooms below) leaves its room
out for the rest of the night (`nights.house_sample`): the record keeps each room's
temperature and setpoint at the start (a room without one starts at its first value), and
the house is the mean at the start plus the mean change of the rooms that count. Whenever
those change (a room left out, a room that starts reporting late) the values are rebased so
they go on from where they were: a room that cooled more or was set back less does not move
the house, start a false recovery or change the depth. A sensor that is gone keeps its room at
its last reading instead (warmer while cooling, colder while heating, so the gap gains neither
saving nor comfort) and the room goes on from its new reading when it is back; a rebase there
would carry what the room did during the gap into the rest of the night. While a contact is on
but not yet open for 3 minutes the room keeps its last reading, so a thermostat's own window
mode does not either.
`rooms_left_out` counts them. Any open window still cuts the return peak and the heat-up rate,
as the valves open for it, and such nights are left out of the model check (draught from the
open room can cool the others a little more). A room left out after heating started (it would
hide a cold room from the comfort verdict), more than half of the rooms left out, or more than
20 % of the expected samples (one per 5 minutes) missing, makes the night invalid: a restart
or outage in the night leaves a gap.

- Comfort is judged only when the recovery started at the plan's `recovery_start` (20
  minutes slack either way: the automation may run every 10 minutes) and that start rested
  on a learnt heat-up rate (the plan's `rate_learnt`): a miss under the 1 K/h guess is the
  guess's, and capping the depth for it would keep the house from measuring its rate. A later switch back (a
  fixed-time schedule, a night without a plan) is late by design, an earlier one (by hand)
  warm by design. A depth that missed comfort
  (warm again later than 15 minutes after the night end, or after `warm_at`) in at least half of two or more
  judged nights caps the depth 0.5 K below it.
- The return rise of a night needs six return samples before the recovery, three after it,
  and the house warm again; a window stops the peak (the valves open for the window), and
  drops the rise when the house was not warm yet. More than 20 % missing return samples drops
  it too. Only nights in which the house cooled at
  least 1 K count. After five such nights the upper quartile replaces the configured rise in
  the economics; until ten it can only raise it, and it is never below 0.5 K. The rise depends
  mostly on the valves opening fully, not on the depth (a deeper setback recovers longer,
  which the recovery energy covers). Measured against the night's return with closed valves
  it is more likely too high than too low; hot-water circulation that keeps the night return
  high would make it too low, which the floor and the ten nights guard against.
- Heat-up rate: the house's, learnt from the nights. Per night the rise from the mean room
  temperature at the recovery start to the temperature when the house was warm again, over
  the hours in between (at least 0.3 K; a shorter recovery than half an hour counts as half
  an hour, so a cold room's sensor dropping out of the mean reads slow, and a fast house can
  still learn under the 1 K cap; faster than 3 K/h is a glitch and gives none; slower than
  0.05 K/h counts as 0.05). A night that was not warm again before the record ended counts
  with the rate so far (it was still heating; dropping it would make the house look
  faster), if it rose at least 0.3 K over at least an hour;
  without a rise it gives none, since a rate near zero would stop every setback and so every
  new measurement. An open window or an invalid night gives none. The plan uses the lower
  quartile of the last five rates from the last 30 days once three nights have one (rates
  stored by an earlier version outside these rules are skipped); until
  then 1 K/h and the 1 K cap, so a rate too slow for any setback ages out and the test nights
  resume. So the rate is what the owner's automation really does, a gradual heat-up in steps
  included, and changes in the hydraulics (valve presettings) show up within a few nights.
  The rooms' own heat-up rates (from each room's cold episodes) are shown but not used by
  the plan. The median trigger of the recovery start also needs the mean up 0.25 K, so in a
  larger house one room changed by hand is not a recovery.
- Dead time (`nights.learnt_heat_up`): each recovery is also split at the first sample 0.2 K
  above the house at the start of heating. The rate after it runs from there until warm again
  (same rules as the whole recovery's rate, a bound when not warm again), and the dead time
  is the time until that sample less what the rate after it needs for the rise so far
  (0-3 h). A whole-recovery rate holds the dead time in proportion to its depth, so a deeper
  setback than the nights it was learnt from starts too early and a shallower one too late;
  split, the start is right for any depth. Once three of the nights the rate comes from have
  one, and each of the others measured by this version (a long dead time, too short a rise
  after it) was warm again within the dead time plus its rise at the rate after it learnt
  (leaving out a slow one would make the house look faster; a shallow one is fine), the plan
  uses the lower quartile of their rates after it and the upper quartile of their
  dead times, plus 20 minutes (the judge slack: the dead time is measured from when heating
  really started, and the owner's automation may run every 10 minutes) instead of the 30
  minute margin; until then the whole-recovery rate and the margin, as before.
- Heat-up rate at the night's outdoor temperature (`nights.heat_up_rate_at`): at the same
  heating power the rise changes by 1/tau per K outdoor (C dT/dt = P - UA (T - T_out), tau =
  C/UA), but a supply that follows the outdoor temperature raises P on a cold night, so the
  sign is the plant's. Once the dead time is learnt, with six nights within 30 days (of the
  last 20; an older night is another season's plant) over at least 3 K outdoor, the slope is
  fitted to their rates after the dead time (vs. the night's mean outdoor, kept within ±0.1
  K/h per K) and tonight's rate is the learnt rate plus slope × (tonight's outdoor - the mean
  outdoor of the learnt nights). Not the whole recoveries' rates: the dead time weighs more in
  a shallow night, and the test depths change with the season, so depth would show up as a
  slope. It is made faster only within the outdoor temperatures measured, by at most a
  quarter of the learnt rate (a few nights' fit is noisy), and only when tonight's outdoor
  temperature is the forecast (the evening's current temperature is warmer than the night);
  slower also beyond them. Without such nights the slope is 1/tau (at most 0.1 K/h per K)
  and only a night colder than the learnt ones is made slower: a missing fit must not start
  heating later. The rate stays within 0.05-3 K/h. The plan stores the rate and dead time it
  used. `HeatUpTonight.limit` (the sensor's `limit`, on the dashboard's row) names the last
  of these limits that applied to tonight's rate: `slope` (the fitted change or 1/tau at its
  limit, only for a night whose outdoor temperature makes it matter; the slope shown is the
  limited one), or `measured`, `faster`, `forecast` and `range`, with which tonight's rate did
  not follow the slope shown.
- Comfort temperature (`data.comfort`, what the night sets back from): until the plan is fixed
  the mean day setpoint now (`learning.day_setpoint` of each room's `RoomLearner.day_value`: its
  setpoint; one below `DROP_SETPOINT_MIN` while the room's window is open (a contact or
  `drop_open`: the thermostat's window mode) or none (the thermostat does not answer) is replaced
  by its last day setpoint of at most `DAY_SETPOINT_KEEP` (1 h) before, tracked through
  `learn()`, else kept as it is). Once fixed, the plan's `comfort`, also in the hour before the
  night and through it. As far as it can, the same rooms at the same values as the night's own
  setpoint (`nights.start_rooms`, the mean of every room's setpoint): a room put to frost counts
  at frost on both sides at once, else it would make the nights look deeper by its distance below
  the others (`depth`, the recovery step, the test depths and `comfort_cap` all read comfort
  minus the night's lowest). An airing as the plan is fixed neither raises nor lowers it. A room
  whose heating is switched off has no day setpoint at once (`track_day_setpoint` forgets it), so
  it is left out of both. As the night starts, `HouseLearner._standing_in` gives `start_rooms` the
  same `day_value` for each room: a thermostat that does not answer or in its window mode starts
  the night from its day setpoint, and its next value is a change from it (`house_sample`), so
  its setback counts. Left over: one that has not answered for over an hour when the plan is
  fixed is left out of both, which moves the cap by its distance from the others. The night record
  (`new_night`) takes `HouseLearner.night_comfort`: the mean day setpoint of the last sample
  outside the night (`HouseLearner.day_setpoint`, through `learn()`, so the replay does the
  same) if it is at most `PLAN_LEAD` before the start, and not below the plan's comfort for that
  night, so an automation that lowers the setpoints before the night window does not lower the
  morning's target and hide a missed comfort; the price: setpoints the owner lowers by hand after
  the plan is fixed make that night look deeper (the model check drops it, the morning is judged
  against the higher target). The replay has no plan for a past night: the day setpoint alone. Without either, or in a night whose plan has no comfort (an earlier
  version's), the learnt comfort: the mean setpoint once it has been unchanged (within 0.05 K)
  for three hours (EMA, `COMFORT_SMOOTHING`), so the steps of a gradual heat-up do not pull it
  down. The learnt one alone lagged the setpoints by hours: replayed, a week whose evenings went
  to 23 °C at 15:00 after 22 °C at midday had 22.0 to 23.0 °C at 20:00 with 23 °C set, and
  21.9 °C on an evening set to 21 °C, which moved the depth cap and the recorded depth by up to
  1 K.
- Warm again (`_comfort_target`): within the setpoint margin of the lowest of where the house
  started, the night's comfort and the setpoint it went back to (`setpoint_morning`, also in the
  record): the highest house setpoint from the start of heating until the watch ends
  (`NIGHT_TAIL` after the night), of the higher of the night's own setpoint and that of the
  thermostats that answer (`house_sample`'s last value: their change from where they started,
  without the rebasing of the rooms that count and without one whose start was a night value:
  one whose setpoint started late, once any thermostat had gone below where it started,
  `setpoint_lowered`; one that answers before the setback starts from its day setpoint and
  counts. A night started by an earlier version, without that field, counts every late start
  as a night value).
  One gone keeps its night setpoint in the night's own setpoint, which would lower the target by
  its share of the step; one gone after going back higher must not lower it either. A morning schedule below the evening's is judged against the
  morning's setpoint, not as a miss. Each step up resets a `comfort_at` the new target is above:
  a gradual heat-up is warm again at its last step, not at the first one it reached, and steps
  still going after the night end are a miss. A schedule that raises the setpoints within the
  watch (after a cooler morning) makes that night a miss (the safe side).
- The last 120 nights with a setback are kept, and the last 14 without one, so nights
  without a setback do not push out what the setbacks taught.
- Known limit: nights tried at a depth the model does not pick still cost or save what they
  do; three nights per depth keeps that small.
- Model check (shadow mode: it only chooses the model of cooling, see the two stages under
  Rooms). When the plan is fixed, it stores what the
  model predicts for its depth (`nights.night_prediction`, the plan's `predicted`): the drop
  below comfort at the lowest, the saving in kWh, the heat-up time until within the setpoint
  margin of comfort (drop - margin over the heat-up rate), the UA, the heat-up rate used and
  whether it was learnt. The night record takes it over, with the plan's outdoor temperature
  and its source (`nights.PLAN_FIELDS`, also kept when the history is learnt again), and
  measures the same in the model's terms: the drop and the degree hours below where the
  house started the night (the model starts at comfort; room sensors that read above or
  below the setpoints keep that offset all night, so the start is the house's own level; a
  warm evening that would have cooled anyway reads as a little more setback) over the
  night's samples (mean deficit × the night's real hours, so a gap does not shorten it), and
  the heat-up time and rise from the start of heating until warm again (one not warm again
  when the record ended counts with the time and rise so far, flagged as a bound).
  `nights.model_check` compares the last ten of each, only for valid nights whose setpoints
  went as deep as predicted (within 0.25 K) and whose heating started at the plan's time
  (within the judge slack): another depth or a later start (the owner's automation) cools the
  house differently from what was predicted. The heat-up time predicted is the plan's dead
  time plus the rise the house really needed at the plan's heat-up rate (so a sensor offset does not shift it; how
  deep it cooled is the drop's check), only for a learnt rate; the rate is the lower quartile
  of the last nights, so the heat-up is usually a little faster than predicted. The outdoor
  temperature is checked only for plans worked out with the forecast (also nights with a
  window open). Each gives the mean predicted and measured
  value, the mean error (measured - predicted) and the mean absolute error of one night. The
  measured saving is the degree hours times the UA the plan used: one night saves about a
  kWh while the meter's days scatter by several, so a night's saving cannot be read from
  the meter. The UA itself is checked against the meter by `model.energy_check`: each of
  the last 30 days of the heat loss fit is predicted with the fit of the days before it
  only (walk forward, so the day does not flatter its own prediction), giving the mean
  predicted and measured heat per day, the mean error and the mean and median absolute error
  of one day (the dashboard shows the median: one wrongly booked day does not inflate it). It
  checks the learnt fit, also when the UA is set by hand. It is worked out again only when the
  days change, in the executor (up to 30 fits of up to three years of days); a failure there
  only drops the check. A heat-up that did not rise at all before the record ended counts
  too (predicted 0 h, the worst case). Nights learnt from the history have no plan and so no
  prediction.

### Cold snap (`cold.py`)

Off by default. While a cold spell is on, the night plan's depth is capped at `cold_snap_setback`
(one more cap in `coordinator._plan_night`, named by `cap_reason` when it is the lowest), and the
away periods (weekly plan and presence) are not lowered below the day temperature minus that
setback (`control.plan_room` with `cold`, passed by `controller._control_room`; reason `cold_snap`).
A cold spell is on when the fresh hourly forecast (`FORECAST_MAX_AGE`) has a temperature at or
below the limit within the next 24 hours from the current hour, or the outdoor temperature is at or
below it now (`cold.cold_spell`). Hysteresis of one degree: on at the limit, off only above it. Not
known (no fresh forecast, no outdoor temperature): not on. It is in memory: a restart works it out
again from the readings. No early stop runs during a cold spell, begun or not (`controller._ahead`); the
night plan is still fixed in the hour before the night and kept while it runs. A cold spell that
starts in that hour changes the depth only in the mode `plan` (`coordinator._plan_night`); a fixed
advice or test keeps its depth. The setback counts from each day's own temperature (`plan_temperature`). A test depth is tried only
within the cap, so a test night is recorded as a test at the depth it had. Holidays are not
changed.

## Comfort and the prediction check (`comfort.py`)

Both are measurements only (shadow mode: nothing is controlled by them; no option).

- Comfort: each sample of a room is judged against its target (`reading.setpoint`, the room's target under control)
  as cold (below it by more than `setpoint_margin`), warm (above it by `COMFORT_HIGH` = 1 K, fixed) or ok. Not judged:
  an open window (contact or fall), extra heat, heating off or frost, missing data, and the warm-up after a raised target
  (until reached, at most three hours) and the cooling after a lowered one (at most a day): a setback is no overheating. A gap counts at most 15 minutes of the earlier sample's class. A share is shown
  only with at least 12 counted hours. Days are kept for 60 days; the sensor shows 7 and 30. The time after a raised
  target is not separately reported as "too cold after the planned start": not done.
- Prediction check: every full hour (UTC hour boundary, tried once per hour) a room is predicted 1, 3 and 6 hours ahead
  when predictable: `cool` (valve closed, at least 5 K above outdoor, learnt time constant: outdoor + (T - outdoor) e^(-h/tau))
  and `hold` (target unchanged for three hours, room in its band, heating working: the target). The baseline is the
  temperature unchanged. A prediction is discarded when a window, extra heat, a target change, a data gap or (for `cool`)
  heating broke it after its start, or when its measurement is more than 10 minutes late. Bounded: 24 pending, 30 days.
- Stored per room in `RoomLearner.comfort` (`comfort.load` reads damaged data as empty). The history replay keeps the
  live days it does not have (`HouseLearner.keep_comfort`, `comfort.merge`). Times compare in UTC.
- Published by the `comfort` sensor (state: the house's `ok` over 7 days; attributes `house`, `rooms`, `predictions`;
  none of them recorded). The Overview shows the sensor as one row; Analysis has the house table in *Comfort*,
  a table per room under the room, and the prediction table in *Prediction check* (own "Read more").
  Diagnostics are unchanged: the per-room stores are keyed by area and redacted like the other per-room data.
- Two more day counters for the suggestions, counted like the classes (the interval's earlier sample, at most 15
  minutes): `warm_idle` (hours `warm` with the valve at most `HEATING_DEMAND` while another room's valve is above it,
  `heated_elsewhere` from `learn()`: the pipes carry hot water then) and `spread_kh`/`spread_h` (K·h and
  hours of the room's sensor spread, `RoomReading.temperature_spread`: the highest minus the lowest of the room's own
  temperature sensors that answer, two or more, not the thermostats standing in for none; not counted with a window
  open or extra heat, but also without a target). The last sample's `idle` and `spread` are in the store, and
  `spread_ids`, the sorted configured temperature sensors: when they change, every stored day's spread counters and the
  last `spread` are set to 0/None (the old sensors' spread says nothing of the new ones). A day stored before them, or
  with a damaged one, loads with 0 (the day is kept); damaged `spread_ids` load as None.

## Suggestions (`suggestions.py`)

Pure logic, measurement only; nothing is controlled by it. Built in `calculate` into `data.improvements` and published
by the `suggestions` sensor (state: how many; attribute `suggestions`, unrecorded). Rather too few than a wrong one:

- `day_degree`: only the weekdays whose plan day temperature is at least `DAY_DEGREE_FROM` (22 °C) and that have day
  hours (`day_hours`: per weekday from the night's end to the next night's start, weekday-specific night times,
  after midnight too, less that weekday's away periods): `data.ua` × their day hours / 7 × 30 / 1000 kWh a month for
  1 K, and that × `const.heat_price` when above 0 (else kWh only). `temperature` is the highest of those days, `days`
  how many. None without `data.ua`, with the summer stop active, outside the heating season (`heating_needed`: the
  mean `outdoor` of `HouseLearner.days` over today and the 6 days before, at least 3 of them, below the summer stop's
  outdoor temperature option, whether or not the summer stop is on; missing data: not the heating season), unless the
  control is on and every room with thermostats is controlled (the plan is then not what every room gets), or when
  it rounds to less than 1 kWh. An upper estimate ("up to"): free heat is not taken off. The dashboard divides
  `kwh_month`/`cost_month` by 1.8 in a house in °F (per 1 °F).
- `warm_idle`: `comfort.room_signals` over the last 7 days: `warm_idle` at least 30 % of the counted hours, at least
  `COMFORT_MIN_HOURS`.
- `sensor_spread`: mean spread (`spread_kh / spread_h`) at least 2.5 K with at least 12 hours, and two or more
  temperature sensors configured now (removing the wrong one ends the suggestion at once; comfort.py also starts the
  counters again). Carries the `entity_ids`; the dashboard shows the spread with the `dk` macro (K, or °F × 1.8).

The dashboard shows them on the Overview under the status (heading, `easy_suggestions` and the list, each card with a
`visibility` condition on the sensor above 0) and on Analysis in the plant group (`help_suggestions` with the thresholds,
the sensor row and the list). The texts' placeholders (`{temperature}`, `{days}`, `{saving}`, `{room}`, `{share}`, `{spread}`) are
replaced by the template's values when the dashboard is built (`dashboard._suggestion_texts`).

## Dashboard pages

Three pages (`build_dashboard`): *Overview* (`_overview`) and *Settings* (`_settings`, from `SETTINGS_GROUPS`) are for
everybody: short, with plain "Read more" texts (`easy_*`). *Analysis* (`_analysis`) has the tables, the detailed graphs,
the rooms and the full explanations (`help_*`). A new option belongs in one section of `SETTINGS_GROUPS`, with a
sentence in that section's `easy_*` text and its details in `help_settings` or `help_automation`.

## Dashboard data

Shown only, never used by the advice or the plan:
- The year's money (`return_excess`): the heat to date × the heat price, the tariff's charge at the
  year's return as it is (the utility's weighted value; `model.tariff_charge`, not the marginal
  `return_tariff_cost`), and the whole calendar year expected: the rest predicted by the heat loss
  fit in use from last year's daily outdoor and indoor means (and sun with the sun fit) of the same
  dates from the day after the meter's newest day (its lag and today are predicted too), only with
  at least 90 % of those days covered; the sun is needed only on the days below the fit's cutoff. Without a usable tariff there is no
  tariff charge and no expected cost: a missing tariff never makes the year look cheaper. The
  settlement is the year's aconto minus the expected cost, only with an aconto and the fixed
  charges set (the aconto covers them: without them the settlement would look too good).
- The return by month (`model.return_by_month`): the plant's return sensor's daily means weighted
  by each day's meter kWh, per month and year to date. Measured, not the utility's volume weighting.
- The night curve: `simulate_setback(..., curve=[])` fills the predicted room temperature of the
  planned depth; the plan keeps it every 30 minutes over the night, and only the newest finished
  night keeps its curve (storage does not grow with the nights).
- The next 3 days (`outlook.py`, the weekly plan sensor's `next_days`, worked out at the end of
  each `controller.async_update`, not at each state write): `control.plan_room` for
  the house (offset 0, no mould limit) every 5 minutes, stepped in UTC, and at each exact change
  (the nights, the recovery start, the away periods, midnight, the holiday's end), with the
  inputs `controller.async_update` puts together. Only what is known now: the night plan fixed or
  previewed for the coming or running night, and for the later nights the plan they would get if fixed now
  (`coordinator._later_nights`: the same `_night_inputs`, `_night_economics`, `_night_caps` and `_night_choice` as
  the coming night, on a copy of the data, with that night's own forecast and weekly plan; only a forecast gives its
  outdoor temperature, else `night_unplanned`; with the control on its comfort is the coming night's moved by how much
  that evening's day temperature differs, without it the setpoints now; a test night planned before counts as one more
  unjudged night at its depth, so the tests step up as they would; stepped in UTC; nothing stored changes and the
  rooms keep the coming night's mould limit),
  the house mode with the holiday ended its heat-up lead before its end, a cold spell and the
  summer stop as they are now, and the preheat at the house's learnt rate from the plan's own
  temperature (its earliest start). Not presence (not known ahead), not a day off found only on
  that day, and not an early stop (it needs the rooms' temperatures): those can make a room cooler
  than shown, and a room's offset and mould limit
  move it from the house's value. Shown only: nothing is controlled by it.

## Design rules

- One owner of setpoints: with the control on, Degree Dealer writes them through Home Assistant's
  climate entities; the thermostat app schedule and the owner's automations are disabled. Cloud is read only.
- The controller stays in comfort mode; Degree Dealer switches to saving.
- Rate limit controller writes (raise once an hour, lower every 3 hours: `plant_control.py`).
- Shadow mode first: recommendations without writes.

## Control modes

Many district heating plants are connected directly: the radiators get the utility's supply
and the controller can only limit the return temperature by throttling the flow. Degree
Dealer therefore advises what the plant can actually control:

- `return` (default): the lowest return limit that still lets every room get enough heat.
  Raise it only when a room is starved while the return is at the limit (the limiter holds
  the flow back); a starved room with the return well below the limit is a radiator, valve
  or supply problem, not a limit problem. Otherwise lower it towards the return target.
- `supply`: the valve-led supply temperature described below.
- `none`: no control advice, only monitoring and setbacks.

## Learning from the history

On the first start (and with the *Learn from history* button) the recorder is used as far
back as it goes: long-term statistics (daily means, kept forever) for the heat loss fit before
the recorded states, and the recorded states (keep_days) replayed in 5 minute steps through the
same snapshot/learn code as live. The heat loss fit only uses days below 12 °C outside. The
sun of a replayed day comes from the weather entity's recorded `cloud_coverage`.

Only a replay that finished (`history.status` is `done`) is not repeated by itself. A status that is still `running`
at start (cut short by a restart), `failed` or `no_recorder` (the recorder was not ready) starts it again at the next
start (`DegreeDealerCoordinator.history_replay_pending`), but only while fewer than `REPLAY_AGAIN_MAX_DAYS` (7) days
were learnt in total: the replay replaces what was learnt with what the recorder still has. A `running` status past
that limit is set to `failed` at start, so it does not show "learning" for ever. A start without a recorder
keeps what the live learner has learnt and only records the status.

## Rooms

A room is a Home Assistant area. The flow pre-fills each area with its
thermostats, temperature sensors (the thermostat's own temperature sensor is
skipped), valve demand sensors (% sensors named valve/heating power/demand),
windows/doors, motion/presence and humidity sensors.

- Room presence (`ROOM_PRESENCE`, chosen by hand, never discovered): the same rule as the house's
  (`control.presence_state`, one at home is enough, away after `AWAY_DELAY`, no answer for
  `PRESENCE_SILENT` counts as home). While the room's entities say away, its target is the house's
  away temperature plus its offset, with the mould limit as for the house's away. Automatic mode
  only, and not while the house is away, arriving after a holiday or on its way home (approach):
  those stay the house's. The state is stored per room, so a restart keeps it. Presence does not
  count as motion, and the history replay does not replay it.
- Room temperature: mean of the temperature sensors, else of the thermostats.
- Valve demand: highest valve sensor, else the thermostats' `hvac_action`
  (heating = 100 %, idle = 0 %), smoothed.
- Open window/door: the room pauses learning and is left out of the supply advice. It counts
  as open once it has been open for 3 minutes (`OPENING_MIN_OPEN`, from the state's
  `last_changed`, also in the history replay): the states are read every 5 minutes, so a door
  open for a few seconds as someone passes was otherwise seen now and then and voided the
  night's record. A contact that does not answer keeps its last known state for 6 hours
  (`OPENING_KEEP`, `openings.py`): open stays open, closed stays closed, then it counts as closed
  again. An open contact that drops out counts as open at once, even before the 3 minutes; a
  contact with no state at all (removed) counts as closed and is forgotten. The memory is kept
  with the learning, so it holds across a restart, and the history replay runs its own. While
  only remembered, a window holds the room at its lowest temperature or mould limit, not the 7 °C
  frost setpoint. In the history replay a state that was
  already on when a recorded day starts keeps its real `last_changed` (`history.carry_over`,
  under the stale weather above); only at the start of the replay it has the start's time, so
  it reads closed for the first sample and open from the next: a night stays invalid once
  marked (`nights.observe_night`), and the room's learning pause starts one sample late. After a
  restart the live states behave the same way.
- Open window from a temperature drop (`RoomLearner.detect_drop`, through `learn()`): the
  room's temperature falling `DROP_K` (1 K) or more within `DROP_WINDOW` (15 min), counted
  from the highest reading of those 15 minutes but from no higher than the room's setpoint
  (plus `setpoint_offset`, below) and its lowest reading of the 15 minutes before them, while the room is at least
  `DROP_MIN_DIFFERENCE` (5 K) above the outdoor temperature counts as an open window until
  `DROP_HOLD` (30 min) after the last such fall, also for a room with a contact. The setpoint
  cap keeps out the start of a setback, whose fast stage (radiator and the air at the
  thermostat, `fast_drop` up to 5 K with a time constant from 0.25 h) can fall as fast: it
  stays above the lowered setpoint. Only a fast stage of more than the setback depth plus
  about 1.6 K could still pass. The cap by the level before keeps out a fall back from a short
  peak (a shower, the sun), also while the room heats up below its raised setpoint or always
  runs below it. A setpoint missing or below `DROP_SETPOINT_MIN` (10 °C: the thermostat's own
  window mode, off or frost) is the last one of the 15 minutes; only the thermostat's own is
  stored, so another lasts no longer than that. `setpoint_offset` is how much warmer than its
  setpoint the room is kept (a thermostat following another room's sensor or with a
  temperature correction, a room heated by its neighbours or the kitchen): `track_offset`
  (through `learn()`) stores one sample of temperature minus setpoint an hour, outside the
  night, without an open window (contact or drop) and once the setpoint has stood for
  `COMFORT_STEADY` (3 h; a setpoint missing or below `DROP_SETPOINT_MIN` restarts the wait), for
  `OFFSET_DAYS` (7); their lower quartile, between 0 and `OFFSET_MAX` (3 K), counts once there
  are `OFFSET_MIN_SAMPLES` (24). The lower quartile, not the median: hours of sun, cooking or a
  room still cooling to a setpoint lowered in the day sit above how warm it is kept, and an
  offset too high lets a fall back to that level count. Without it the cap is the setpoint
  alone, and it counts only once the thermostat's setpoint (`drop_setpoint`, not its window
  mode) has stood for `OFFSET_STEADY` (45 min, `drop_setpoint_since`), and not while the
  setpoint is the one before (missing or window mode: it may have changed meanwhile, so a
  window that sends the thermostat to frost before it is seen counts from the setpoint alone): at the start of a
  setback the lowered setpoint alone caps it, as before; 45 minutes in, the fast stage (time
  constant from 0.25 h, at most 5 K) falls at most about 0.8 K below the level of the 15
  minutes before. 30 minutes were too short: a fast stage of 4 K still falls 1 K from 15 to 30
  minutes, so the offset let such a setback count (a grid of 6160 setbacks of 0.5 to 4 K, fast
  stages up to 5 K, time constants 0.25 to 3 h and offsets up to 3 K finds none at 45
  minutes). A fall back from a peak of more than 30 minutes to 1 K below how warm the
  room is kept counts as a window. On a recorded week the rooms were kept 0.2 to 2.6 K above
  their setpoints (median; lower quartile up to 1.9 K), and a window had to fall up to 3.4 K
  before. A window opened during a setback is seen only once the room is 1 K below the lowered
  setpoint (plus the offset, once the setpoint has stood for 45 minutes). A sensor's noise is about 0.3 K. Readings before the fall stay in the 15 minutes,
  so a fall followed by a level stretch is seen again for up to 15 minutes: the room counts as
  open for 30 to 45 minutes after it stops falling, then closed even if the window is still
  open (the room levels out). A room without a thermostat (a stairwell with only a temperature
  sensor) never has a setpoint: how warm it usually is stands in for it (`typical_level`, the
  room's attribute of that name): `track_level` (through `learn()`, only for a room without
  thermostats in its options or one kept unheated, below) stores one sample of its temperature
  an hour, outside the night and without an open window (contact or drop), for `OFFSET_DAYS`
  (7); their lower quartile counts once there are `OFFSET_MIN_SAMPLES` (24), the lower quartile
  for the same reason as `setpoint_offset` (hours of sun on the stairs or a warm neighbour do
  not raise it). It learns only while the house is heated: a thermostat that heats is set to
  `DROP_SETPOINT_MIN` or more (`RoomReading.setpoint_max`: of two in a room one may heat while
  the other is at frost, a mean below it), or the house has no thermostats. A holiday or summer
  with every thermostat off or at frost would teach a colder level that hides a window for the 7
  days after. Meanwhile `HouseLearner.hold_levels` moves every room's level samples later by the
  time since the sample before (at most `LEVEL_HOLD_GAP`, 1 h: a longer gap, Home Assistant
  stopped, is not known to be unheated), so the 7 days count heated time only and a holiday or
  summer longer than that keeps the level learnt before it instead of leaving the room without
  one until 24 new samples. The history cannot hold a level over a holiday longer than the
  recorder keeps: after a replay a room still counted from its level, without one from the
  history, keeps the live learner's
  (`HouseLearner.keep_levels`). Such a
  room has no setback of its own, so no fast stage to keep out; the level keeps out a room
  warmer than usual falling back, and the level before a short peak. Its fall must come in
  `DROP_LEVEL_STEPS` (2) readings of the 15 minutes that each fell below all before them: the
  stairwell's sensor reads in whole degrees (21.1 and 22.1 °C on a recorded week, a step or two
  a day), so one step is `DROP_K` while the room may only have crept across it, a sensor
  flapping across that step (21.1, 20.1, 21.1, 20.1) is still one, and two new lows are a real
  fall of more than 1 K. That week replayed learns a level of 21.1 °C and finds no window. As a
  room with a contact, a stairwell seen open is left out of the night, and one left out after
  the heating started makes the night invalid (a door opened in the morning costs a night,
  never a cheaper setback). A room whose thermostats have all been off or below
  `DROP_SETPOINT_MIN` for `UNHEATED_STEADY` (3 h, `RoomLearner.kept_unheated`; a heating or
  unanswering thermostat or a contact that is on restarts the wait) is kept unheated (a guest
  room at frost): it learns and counts from its level in the same way. Its offset to the frost
  setpoint is not learnt: the neighbours heat it, not its thermostat, and a guest room at 15 °C
  with 7 °C set would be capped at `OFFSET_MAX` and miss every window. A thermostat's own window
  mode is over before the 3 hours, and in its first 15 minutes the setpoint before counts anyway.
  The dashboard shows the level as *Usual temperature* for such a room, and until it counts the
  hourly samples it has (`level_samples`). Without the outdoor temperature (the last one counts
  for `DROP_OUTDOOR_KEEP`, 1 h, `HouseLearner.drop_outdoor`: it changes a few K in an hour, and
  a gap of the sensor must not stop the detection; only this check uses it, the advice and the
  night see none), a setpoint (or such a level) or 15 minutes of readings before the fall nothing
  is detected; a change in the room's set of temperature sensors clears the readings, so a
  sensor going unavailable does not move the mean as a fall. It is handled as a contact: the
  room pauses learning and humidity, is left out of the advice and the night (frozen at its
  last reading), and its mould figure is the one with a window open. The few minutes of the
  fall before detection are in the night's record, but such a night leaves the room out and
  is not in the model check. Kept in the stored learning, so a restart keeps a room open.
- Motion: shown per room; meant for room setbacks in a later phase.
- Mould (`mould.py`): the relative humidity at the room's coldest surface, the room's vapour
  pressure over the saturation pressure (Magnus) at T_out + f_Rsi (T_in − T_out). f_Rsi is a
  setting, 0.7 by default: DIN 4108-2's minimum for a corner, chosen so that 20 °C and 50 % at
  −5 °C give 80 %. Each room learns (`RoomLearner.update_humidity`, through `learn()`, so the
  history replay fills it too) an exponential mean over about a day of its vapour pressure,
  temperature and the outdoor temperature (a sample with a window open is outdoor air and is
  skipped; a gap counts as at most an hour; after a day without samples it starts again). The
  risk is judged on the surface humidity of those means (IEA Annex 14, ISO 13788: 80 % as a
  mean, so a shower hardly counts): `ok` below 70 %, `elevated`, `high` from 80 %; only once
  the mean holds six hours and its last sample is at most two hours old.
- The night setback keeps every room with a humidity sensor and a thermostat setpoint at or
  above its lowest temperature for the coming night (`mould.night_min_temperature`): the day's
  mean surface humidity with the night in it stays at most 80 % (the ISO 13788 / IEA Annex 14
  mean criterion) and the night itself at most 90 %. The vapour pressure is the day's mean, else
  one up to a day old, else the reading now with the window closed (a room that cools keeps its
  water, so its humidity rises). Conservative: the night counts its whole window at the lowest
  temperature, day and night are judged at the night's outdoor temperature (the forecast, else
  `EVENING_MARGIN` 3 K below the colder of the evening's reading and the day's mean, as the
  evening is warmer than the night), and buffering in walls and furniture is left out. A room
  with every thermostat off is not set back and does not count; one whose thermostat does not
  answer counts with its setpoint at comfort. The setback is the same for every room, so the room with the
  least to spare sets it: in house terms comfort − (setpoint − limit); during the night the
  setpoints are the night's, so the values the plan was fixed with are kept. That raises the lowest room temperature of the economics and the cap
  (`coordinator._mould_limit`; the cap rounds down once). Without the night's outdoor
  temperature a house with such rooms gets no setback below comfort. Without a humidity sensor
  (or a reading) nothing changes.

## Thermostat control (`control.py`, `controller.py`)

Behind the *Control thermostats* switch (administrators only, off by default). `control.py` is pure
logic, `controller.py` reads the states, writes and stores. It runs after every calculation and at
once after a change by the user.

- **Target and setpoint** are two things. The target is what the room should be, the setpoint what
  the thermostat is told: target + the regulation's offset. All learning sees the target only
  (`coordinator._room`), or the offset would read as a warmer comfort or a shallower night. Live it
  comes from the controller; in the history replay from the recorded state of the room's climate
  entity (`controlling`, `temperature`). A setpoint below `DROP_SETPOINT_MIN` is passed on as it is.
- **Priority**: room off, summer stop, away/holiday, acting ahead, night, weekly plan. A boost and then a change by
  hand go before the plan's temperature, not before an open window. Away never heats more than the plan
  and stays above the mould limit. In the night the plan's day waits and the setback counts from the evening's day
  temperature (an away period ends as the night starts), so the plan's economics and `recovery_start` hold.
- **By hand**: a confirmed setpoint that changes is the user's. It moves the target by the same amount
  until `Plan.key` changes: the next change of the plan, or the end of the night (one key for setback and
  recovery). With `override_mode` it holds for some hours or until resumed; those wait while the plan is for the
  whole house (`HOUSE_REASONS`).
- **Night temperature**: with the control on, `_plan_night` fixes the depth down to the weekly plan's night
  temperature (`night_mode` `plan`, the plan's mode is then `plan`), limited by the time the night leaves to heat up
  again, 1 K while the heat-up rate is not learnt, `comfort_cap`, and no setback without an outdoor temperature. A night that has started
  without a plan gets this one from then on; `economy` picks the best depth within it. Test nights go before both, and only with the night's outdoor temperature (`coordinator._night_choice`). A night already running keeps its plan. Without the control the depth is economic only.
- **Heat-up in steps** from `recovery_start`; the end of the night (without Preheat: `warm_at`, or an earlier change
  of the weekly plan) always gives the full target. The
  learnt heat-up rate follows the slower heat-up, so later starts move earlier.
- **Regulation**: slow integral plus a small direct part, at most ±3 K, only from the room's own
  sensors that reported within 6 hours. It learns only near a target that has stood an hour, not
  with an open window and not when the valve is already fully open or closed (a starved room must not
  wind the setpoint up).
- **Writing** (`decide`): a new target at once, per thermostat (`ThermostatState.target`), so one that
  was offline gets it when it is back; the regulation at most every 15 minutes and for at least 0.75
  of a step. Resent after 10 minutes; after three tries a repair, then hourly.
- **On its way or by hand**: a setpoint that is neither the one sent nor one from before it
  (`ThermostatState.pending`) is by hand. A state listener notes the moment a thermostat takes what was
  sent, so a change by hand before the next update is seen; a slow thermostat's old value is not.
- **Only what heats**: modes `heat`, and `auto` on a device that cannot cool. A room whose thermostat has
  not taken its setpoint counts in the learning with the setpoint it shows.
- **Not matched to the plan** (known): a room already kept lower stops at the lowest room temperature, so the
  house's setback can be shallower than planned.
- **Never left behind**: the thermostats get the day temperature when the switch is turned off, a
  room is taken out or the entry is removed. Missing presence, distance, workday or temperature never counts
  as away, off or cold.

Settings that are also entities (`const.LIVE_KEYS`) stay in the entry's options, the one place for
them. A change of only those is applied without a reload or a learning sample
(`coordinator.async_apply_settings`); anything else (the control mode, the
meter's delay, a room's settings) reloads the entry. The entities and the action reject a night of
no length or one that runs into the next (`model.night_times_error`), and reversed limits
(`entity.settings_error`).

### The valves set directly (`valves.py`)

Off by default per room (`valve_control`). A PI controller on the room's own sensor: 40 % per K, and an integral of 12 % per K
and hour that starts at 20 % and learns only when the target has stood for a while, nothing else moves the temperature and
the valve is not fully open or closed.

- The thermostat stays in charge of its valve, so its setpoint is the target + 1.5 K + the regulation's integral. The regulation's fast part is
  left out: it would only cost battery.
- `ValveState` holds the opening from before, stored, so it is given back also after a restart. It is forgotten
  only once the valve shows it, is gone, or is set by something else. Every way out gives it back: the
  switches, a missing sensor, a removed valve, unloading, a failed update and a fault in the room. Only a crash cannot.
- An opening not reported after three tries, or moved four times by something else, means the thermostat decides itself:
  setpoints again for a day, and a repair.
- A number that can be set may be only a limit: it is never taken as the measured position while the room has a valve sensor,
  and not used for what needs one (a valve that leaks).
- In ha-dev's simulated house the room's deviation from its target (standard deviation, heating days without much sun) was
  0.1-0.3 K, against 0.03-0.13 K with setpoints: its thermostats regulate ideally. The valve control is for thermostats
  that do not. Not tried on real ones.

### The heating plant (`plant_control.py`)

Two parts, each behind a switch of its own, independent of *Control thermostats*. Both run in `ThermostatController.async_update`, under its lock.

- `PlantControl._update_plant` writes `data.advice` to the entity the advice is relative to (`plant_entity`). `next_value` is
  pure and says why nothing is sent. The advice alone would ratchet: valves closed in the night, an absence or the summer read as "too hot
  water", and rooms heating up as starved. So it is lowered only in a settled day, and raised only for rooms that are read now and
  not heating up (`PlantState.warming`: a setpoint that went up, a night's recovery, an absence; until warm, 3 or 6 h at most). After a raise that value is the floor for 7 days, or the limit would swing between cold rooms and its target.
- A supply temperature follows a fall of 3 K outdoors 1:1 (about a normal curve's slope); `for_cold` is what comes off again. With the controller's highest supply temperature as the
  entity, its own weather curve stays in charge below.
- `before` is the owner's value. Unloading, stopping and 2 hours without advice give it back only when it is higher (`resume`
  is where it goes on); turning off and removing the entry always. The setting is listened to
  (`PlantControl.note`): a value shown and then different is the owner's new one, before any way out can write over it, except back to
  the old value within 4 minutes, which is a controller that did not keep it. `leaving` ends as soon as the value has stayed or somebody
  has set another. A call that may still be on its way (`force`) is always followed by the give-back, whatever is shown. A sensor or thermostat silent for 6 h is not read.
- A reload cannot be told from an unload: it gives the limit back and leaves the boiler as chosen, then takes over again.
- `_update_boiler`: any room that wants heat (`wants_heat`, with hysteresis) turns the relay on. Every way out leaves
  `boiler_fallback`. Not a safety device: the boiler must have its own.
- Not tried on a real plant or boiler. Whether the ECL keeps the return reference written over Modbus is not known; the check of the value finds out.

### The weekly plan (`weekly.py`)

One plan for the house in the options (`const.WEEK_KEYS`), no schedule helper: per weekday a day, night and away
temperature, the night's end and start, and away periods. A room has only an offset. Missing keys of a day fall back to
the general ones (`night_start`, `day_temperature`...), which older entries have.

- `model.night_of` gives the night that follows a day; the end is the one of the morning's weekday. All windows
  (`next_window`, `recent_window`, `in_window`) take seven times, so learning, advice and control see the same nights.
- After midnight, until a night that starts then, the plan is still the day before's (`plan_date`).
- `act_ahead`: preheating uses the room's heat-up rate (the house's without one) and the dead time; an early stop needs
  the temperature, outdoor temperature and a learnt cooling, else the room is heated until the change. Once begun it goes on until the change.

### The options (`automation.py`)

- **Summer stop** (`Plan.key` changes with the plan, so a change by hand ends as usual): the outdoor temperature, not from a sensor silent for 6 h, damped over 24 h, measured for as long before a stop; 6 h without one heats
  again. A room without a temperature is never stopped.
- **Usual return** (`returns.py`): the option off deletes what was learnt. A return only counts when somebody answers home and the
  absence was followed until then (neither Home Assistant nor the presence silent for more than 20 minutes: `lost`). The median return of alike absences, with 70 % of them
  within 45 minutes of it, else none. Begun, it goes on until an hour after the time (`Absences.heated_for`, stored): the lead shrinks as the rooms warm.
  It is a guess, so it starts no extra heat source, holds back `hold_temperature`, and the plant control lowers nothing. The times are in the
  control's store only: not in the log, the recorder or the diagnostics. `expected_return` on the house mode is not recorded either, but every user
  can see it. Rooms with their own presence are heated up too, as on the way home: who comes first is not known.
- **Way home**: the distance must have become clearly smaller, so somebody working within it is not on the way all day.
- **Valve exercise**: one room at a time. `ThermostatState.exercise` keeps the opened setpoint from being read as
  a change by hand, whatever the thermostat shows. Taken late, it is recognised for an hour (`opened`). If Home Assistant stops during it, the setpoint stays until it is back.
- **Drop**: the fall of the temperature of `learning.py` counts as a window in a room without a contact.

### Extra heat sources (`heat_source.py`, `heater_control.py`)

- `heat_source.decide` is pure: conditions in, "on"/"off" to send out, the reason in `HeaterState.reason` (the sensor's
  state). It pays when power price <= heat price × efficiency × (1 - margin). The return tariff is not in it, and solar
  surplus counts at the buy price: both can only make it run too seldom.
- Prices: the chosen sensor (unit per kWh or MWh required, not silent for 3 h) or BattMind's `price_chart` on its
  `powerwall_action` sensor while `valid_until` holds, only rows with `forecast` false. No price: off.
- Who it belongs to and whether it must be switched off go by `switched_on` (a heat pump in any mode but off, also while it
  waits at its setpoint); only the learning goes by `heater_running`. One of ours set to another mode than heating is let go.
  A heat pump without a meter counts no saving.
- `HeaterState.on` means Degree Dealer switched it on and has not seen it off since; it stays responsible until then
  (`stopping`, sent again every update, the repair `heater_stuck_on`). One that is on without it is the user's.
- Stopped on every way out: the control switch, unloading, the room or source taken out, a failed update, and Home Assistant's
  shutdown job (before the stop event, on which the plugs' integrations close). A replaced source that is not off yet stays in
  `rooms` as `area|entity` until it is. When there is no next update the radiators set lower get their target back.
- While it heats, the room's thermostats are set 1 K below the target (`hold_back`), not the target itself: the plan, the
  learning and a change by hand see the room's real target. Still 0.7 K too cold after 45 minutes: both heat.
- BattMind: `battmind.hold_battery` for 15 minutes, again at every update, 0 to release. Every loaded battery is asked, and one
  that refuses (a planned sale) is enough: it waits 15 minutes.
- Learning: while it runs and for an hour after, the room is handled as with a stove (`RoomLearner.track_heater`), and
  left out of the night. A day with more than a quarter of an hour of it is left out of the heat loss fit and the
  savings (`heater` in the daily record): its heat is not on the meter.

### Cost without the lower temperatures (`savings.py`)

The meter cannot show what a house kept warm would have used, so it is estimated per day:

```
saved kWh   = UA * mean(K the house was below its day temperature) * 24 h
saved money = saved kWh * heat price - return tariff of the heat put back
```

- Every sample gives each room's distance below its day temperature, from the setpoint going below it until the
  room is within 0.3 K again or has stopped getting warmer for 2 h (at most 12 h). Under control the day temperature is the weekly plan's with the room's
  offset (recorded as `day_temperature` on the room's climate entity for the replay);
  otherwise only the night counts, from the setpoint before it.
- The house is the mean over the rooms with a temperature, as the indoor temperature UA is learnt with.
- In doubt it counts nothing: an open window, a setpoint below 10 °C (window mode, frost, summer stop), and the
  distance a room already had below its day temperature as the lowering began or an open window gave it. A fall faster
  than the room cools by itself (its learnt time constant, else the house's, else `TYPICAL_TIME_CONSTANT`) is not
  counted: it is a window nothing reports, or the radiator's own warmth leaving. A lower
  temperature chosen by hand is the room's own, not a lowering (`RoomControl.usual`), and hours without samples
  count as not lowered.
- The return tariff is charged on the stored heat (UA * time constant * K regained) and the heat loss while heating
  back up. Without the tariff or the time constant the money is unknown, never higher.
- The saving is known only for days the heat loss fit could use (whole days below 12 °C with the meter's heat), at
  today's UA, prices and tariff, so past days change a little as UA is learnt. The history shows every day of the
  meter; the others count with their cost and as nothing saved.
- A replay of the history keeps the days measured live (`HouseLearner.keep_lowering`).
- Days without a measured lowering, or before UA is learnt, get a rough estimate (`assumed`, shown with ≈; `rough_day`), a user
  decision: the owner wants to see what a day would have cost although nothing was recorded of it. The heat loss is the day's own heat
  less hot water per K to the outside, never above a known UA. A day without a record of the lowering takes the thermostats' usual
  setback (`earlier.assumed_day`), without the heating up after it and with a slow house (`SLOW_TIME_CONSTANT`) until its time
  constant is learnt. Not from the first measured day on, not at 12 °C or more outdoors, and not without any setpoints seen: then it stays unknown.
- `setpoint_mean` and `setpoint_drop` in the daily record are the thermostats' mean setpoint over the day and how far it was below the
  day temperature while any room was lowered, over the lowered rooms: not a mean of the day (21 °C and 8 hours at 18 °C is 20 and 3).
- The days before the recorded states (`earlier.py`): the replay notes each room's setpoints while Degree Dealer did not
  control it, and `usual_setbacks` makes the usual start, end, day and night temperature per weekday of them (at least 3 nights,
  and half of those seen; stored as `HouseLearner.own_setbacks`, as a later replay may only see Degree Dealer's own). The hourly
  statistics of the room sensors then go through `track_lowering` with that schedule. The day temperature is the median of the 3
  hours before the start, never above the afternoon's median or the recorded setpoint. A night counts only when the room cooled
  0.5 K and at least half of it was heated back up, so a year without the setback, or with other times, normally gives nothing or
  too little (a room the sun warmed all day and again the next morning can still look like one). The mean is over all rooms: one
  without a sensor, or with an extra heat source (when it ran is not known), counts as not lowered. Fewer than 3 nights seen do
  not replace a stored setback. Such days have `estimated`; a measured day always replaces it.

### Messages (`notifier.py`)

Run as a background task after the calculation, so a phone service that hangs cannot stop the control. What was sent is
stored apart from the learning. The log never has the message or the error's text: both can name rooms and people.

### The debug file (`debug_export.py`)

The diagnostics plus the recorder's last 72 hours of the entities the rooms and the plant are configured with and of
Degree Dealer's own room thermostats and house sensors (not the house mode, weekly plan, savings or heat sources), gzipped
JSON in `<config>/degree_dealer_debug`, the 5 newest per entry, removed with the entry. Only a few attributes are kept,
never friendly names. Room names are replaced as in the diagnostics; motion and presence entities and the extra heat
sources are left out, since they tell who is home. The recorder is read, its states turned into rows and redacted in the
recorder's executor, the file written in Home Assistant's; only the diagnostics are gathered in the event loop. A recorder
error still gives a file (history `error`). The notification also links a new GitHub issue (`issue_link`, form
`.github/ISSUE_TEMPLATE/bug_report.yml`) prefilled with the integration's version, Home Assistant's version and the heat
source type only; the file is not in that link and nothing is sent. The button is for administrators. The view serves only names of the export's
own pattern, to an administrator or a signed link: the notification's link carries the session of who pressed for an
hour (the websocket connection's or the request's refresh token, read by `download.session_token`), and every user sees
notifications, so the text says anyone who sees it can use it. Pressed by an automation (no session; the content user
would be refused) the notification names the file only. One export of an entry runs at a time. The removal of the entry
waits for one that is being written; one that waited for the removal, or comes after it, is refused. The link, the view's checks,
the lock and the removal are shared with the history files (`download.py`).

### The history as CSV (`history_export.py`)

The columns and the format are described for the user in `docs/history-csv.md`. Two files per export in
`<config>/degree_dealer_history`, the 5 newest exports per entry, removed with the entry; written all or none. An
export in the same second as another gets the next second in its names, and one that fails removes only what it wrote.

- Only what is stored: the days (`HouseLearner.days`, `meter_days`, at most `MAX_DAYS`) and the nights (`trim_nights`).
  Months are not stored. No recorder is read.
- The costs and savings are the `Day`s that `savings.summary` rounds for the dashboard (`coordinator.saving_days`), so the
  files and the dashboard cannot disagree. They are kept beside the data, not in it: the diagnostics copy the data.
- Days without the meter's heat are rows too, with the heat and money empty. Unknown is an empty cell, never 0.
- English texts give `,` and a decimal point, the others `;` and a decimal comma. The UTC offset is written `UTC+01:00`, as
  a spreadsheet would work out `+01:00`. Texts that look like a formula get a `'`; the columns of numbers do not.
- `lowered` has a column that says when it comes from the hourly statistics (the record's `estimated`): a day without a saving has
  no other mark. The planned setback is `predicted.depth`, so it is empty whenever the model had no calculation for the plan.
- No room names, no presence and no extra heat sources. The setpoints can still show when nobody was home, so the button is
  for administrators and the notification asks to look first.
- The data is copied in the event loop, formatted and written in the executor.
- Export only. The days feed what is learnt about the house, so a file is never read back.

## An open window (`open_window.py`)

Only informs. The opening is the contact's own time, and a contact that stops answering keeps it. The water in the air counts only
from a humidity sensor that has reported since: a room that cools lowers the water worked out from a value that stands still.

## Faults and hints (`health.py`)

Pure logic; the state is stored in `RoomLearner` (`valve`, `extra`, `heat_ups`) and `RoomControl.manual`.
It is fed by `coordinator.learn` and judged in `coordinator._problems`. The valves are followed live only: in the
replay Home Assistant's own downtime looks like hours in which nothing moved.

- What cannot be judged is not judged: a gap of 20 minutes, an open window, no supply temperature or no
  room sensor ends or holds an episode. A fault needs two judgements in a row (`FAULT_EPISODES`), and one good
  one clears it.
- A room with a cold radiator is excluded from the advice. When more than half of the rooms with thermostats
  have one, none is: the cause is the water, and the advice must still react.
- A thermostat's usual reading above its room (`valve["rest"]`) is learnt with the valve closed, so one behind
  a curtain is no leak. More than 2 K is not learnt (`REST_MAX`), and nothing is reported before three closings:
  a leak that was there from the first day is not found.
- Only a thermostat that has followed its radiator (`valve["near"]`) is judged, and a leak only in the dark: the sun
  on a thermostat looks the same.
- Heat-ups are only compared with those of the same kind (own thermostat, direct, steps; replayed ones of a controlled
  room are never judged, as the history does not say which): steps are slower by design.
- Two faults have no room (`area_id` and `room` are None): `no_heat` replaces the rooms' `no_progress`, and `uses_more` compares the
  meter's last week with the fit of the days before it. Colder days than any of those are left out, as what the house uses then is not known.
  Without its highest day the week must still be over the limit: an outage books all its heat on one day.
- Extra heat drops the running measurements and pauses the regulation and the comfort samples, never the
  mould mean.

### House sensors gone (`house_sensors.py`)

Pure logic, information only: a repair per chosen sensor kind (`house_sensor_supply`, `_return`, `_outdoor`, `_meter`),
judged in `coordinator._update_house_sensor_issues` every update, with UTC times. Not one of the problems on the dashboard,
because those are per room or house-wide and the house-wide ones raise no repair. Nothing is controlled by it.

- *Gone*: no state (removed, renamed or disabled), unavailable or unknown, a state that is no finite number (nan and inf
  are no value, as in `coordinator._number`). For the heat meter also a unit that cannot be read (a fuel meter without
  heat per unit). A supply, return or outdoor temperature whose unit is no temperature (W, %, …) is gone as well (the outdoor one
  gives way to a weather entity); °F and K are converted, a missing unit is °C.
- *Room sensors* (`house_sensor_room`): one repair for all rooms, listing `Room (sensor)` for each sensor gone for 2 hours.
  Every room counts, also one excluded from the supply and return advice (`ROOM_EXCLUDE` only keeps it out of that advice).
  Each sensor has its own wait in memory. While one waits the repair is kept, so its ignore stays; a change in the listed
  sensors re-creates it with the same ignore (Home Assistant keeps it). An active repair whose listed sensors all work
  again is deleted; an inactive one (after a restart, with its ignore) is kept while any sensor is still gone.
  What is used instead, in `_trusted` terms: the room's other sensors; else the thermostat's own temperature, which
  the regulation never uses for fine-tuning (a climate source is not trusted); else no temperature. The room stays
  controlled by the plan; only the fine-tuning by room temperature pauses.
- *Supply reference* and *return limit* (`house_sensor_reference`, `house_sensor_limit`): judged only in their control
  mode and only when the option is a sensor (a number entity gets no repair); instead of them the measured supply or
  return temperature is used. Without a measured supply temperature the supply advice stops (`advise_supply` returns
  None without a base; district heating requires the supply sensor, other sources do not).
- Temperatures: the wait is 2 hours, in memory only. It starts at the first update of the run that sees the fault, so a
  restart starts it again (a short outage across a restart does not raise a repair).
- Heat meter: the wait is 36 hours, stored in the learning store as `{"meter": [entity_id, seconds]}`. The stored seconds
  are the fault time observed by the runs: each update that sees the fault adds the time since the previous update of the
  run (0 at the first update of a run), so time with Home Assistant off never counts. The repair also needs 2 hours seen in
  the current run. A stored entry that does not fit (not a list of an entity text and a finite number ≥ 0) is dropped.
- While a fault waits, the repair is neither created nor deleted, so one raised before a restart keeps its ignore.
  It is deleted when the sensor gives values again, when the sensor is changed (the old name goes at once), when the sensor
  is no longer chosen, or when the meter's daily statistic is read.
- Outdoor is no fault while the weather entity gives a usable temperature (the house takes that instead).
- The meter's state is not read while its daily statistic is (the statistic gives the days).
- The learning history replay keeps the stored meter fault time.
- Errors in this check are logged and do not stop the update or the thermostat control.
- Limits: a sensor that stops but keeps its last value is not reported, and a steady value is not a fault.
- The repair is not deleted on unload, like the other repairs; it is deleted on removal of the entry.

## Phases

1. Measurement and advice (implemented): rooms from areas, learn UA, cooling
   and heat-up rates, supply advice, return target, night setback economics.
   Thermostat control (implemented, off by default): see above.
2. Valve-led supply temperature and return guard (implemented, off by default): see *The heating plant*.
3. Optimum start and economic setback (implemented; for the weekly plan's away periods as an option).
4. Per-room diagnostics: which radiators raise the return when they open
   (hydraulic balancing hints).

## Open questions

- ECL application and what S1-S6 are connected to.
- Domestic hot water: tank or instant heat exchanger, circulation?
- Utility motivation tariff: answered for the first installation: settled on the year's
  (volume weighted) return; only a year's return above the expected return costs extra.
  Price and temperatures come from Dansk Fjernvarme; the fixed rate is the fallback.
- Whether ECL Modbus parameter writes are stored in flash (write endurance).
