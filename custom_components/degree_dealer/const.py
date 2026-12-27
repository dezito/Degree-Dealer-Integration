"""Constants for Degree Dealer."""
from __future__ import annotations

from datetime import time, timedelta
from typing import Any

from homeassistant.const import Platform

DOMAIN = "degree_dealer"
MANUFACTURER = "Degree Dealer"
DEFAULT_NAME = "Degree Dealer"
PLATFORMS: list[Platform] = [
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.DATETIME,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TIME,
]

UPDATE_INTERVAL = timedelta(minutes=5)
STORAGE_VERSION = 1
# seconds between saving what has been learnt (also saved on unload): well under UPDATE_INTERVAL (300 s), or every
# update would postpone the write again and a crash would lose far more than a few minutes
SAVE_DELAY = 60
# A replay that did not finish is started again at the next start only while less than this many days were learnt
# in total: a replay replaces what was learnt with what the recorder still has (purge_keep_days, 10 days by default,
# fewer or more), so it must not run by itself over a week or more of live learning. The button always can.
REPLAY_AGAIN_MAX_DAYS = 7

# Heating plant
CONF_SUPPLY = "supply_temperature_entity_id"
CONF_RETURN = "return_temperature_entity_id"
CONF_OUTDOOR = "outdoor_temperature_entity_id"
CONF_WEATHER = "weather_entity_id"
# the sun for the heat loss fit: solar power (W) or irradiance (W/m²); else the weather's cloud cover
CONF_SUN = "sun_entity_id"
CONF_SUPPLY_REFERENCE = "supply_reference_entity_id"
CONF_SUPPLY_MIN = "supply_min_temperature"
CONF_SUPPLY_MAX = "supply_max_temperature"
# what the controller can control: the supply (mixing loop, heat exchanger, boiler, heat pump),
# only a return temperature limit (directly connected district heating) or nothing
CONF_CONTROL_MODE = "control_mode"
CONTROL_SUPPLY = "supply"
CONTROL_RETURN = "return"
CONTROL_NONE = "none"
CONTROL_MODES = (CONTROL_RETURN, CONTROL_SUPPLY, CONTROL_NONE)
CONF_RETURN_LIMIT = "return_limit_entity_id"
CONF_RETURN_LIMIT_MIN = "return_limit_min_temperature"
CONF_RETURN_LIMIT_MAX = "return_limit_max_temperature"

# Rooms: one per Home Assistant area
CONF_AREAS = "areas"
CONF_ROOMS = "rooms"
ROOM_AREA = "area_id"
ROOM_CLIMATES = "climate_entity_ids"
ROOM_TEMPERATURES = "temperature_entity_ids"
ROOM_VALVES = "valve_entity_ids"
ROOM_OPENINGS = "opening_entity_ids"
ROOM_MOTION = "motion_entity_ids"
ROOM_HUMIDITY = "humidity_entity_ids"
ROOM_EXCLUDE = "exclude_from_supply"
# thermostat control: whether Degree Dealer controls the room's thermostats once the switch is on
# (missing in rooms saved before it existed: yes)
ROOM_CONTROL = "control_thermostats"
# whether the room's valves (a number or valve entity) are set directly (valves.py); missing: no
ROOM_VALVE_CONTROL = "valve_control"
# an extra heat source (heat_source.py): a switch or a climate entity, the power it uses (W), its own meter (energy or
# power) and the kWh of heat a kWh of power gives
ROOM_HEATER = "heater_entity_id"
ROOM_HEATER_POWER = "heater_power"
ROOM_HEATER_METER = "heater_meter_entity_id"
ROOM_HEATER_EFFICIENCY = "heater_efficiency"
ROOM_HEATER_KEYS = (ROOM_HEATER, ROOM_HEATER_POWER, ROOM_HEATER_METER, ROOM_HEATER_EFFICIENCY)
# who uses the room: the presence entities (the house's kinds); nobody of them in the room is away for the room
ROOM_PRESENCE = "presence_entity_ids"
ROOM_ENTITY_KEYS = (ROOM_CLIMATES, ROOM_TEMPERATURES, ROOM_VALVES, ROOM_OPENINGS, ROOM_MOTION, ROOM_HUMIDITY, ROOM_PRESENCE)
# a room counts as occupied this long after the last motion
OCCUPIED_MINUTES = 30
# a window or door counts as open once it has been open this long: a door opened for a few
# seconds as someone passes must not void a night's learning (the states are read every 5 minutes)
OPENING_MIN_OPEN = timedelta(minutes=3)
# a window or door contact that stops answering keeps its last known state this long, then counts as closed
OPENING_KEEP = timedelta(hours=6)

# Weather forecast for the night's outdoor temperature (the weather entity's hourly forecast)
FORECAST_REFRESH = timedelta(minutes=30)
# a forecast read longer ago than this is not used (the current outdoor temperature is)
FORECAST_MAX_AGE = timedelta(hours=3)

# what heats the house. Only district heating has a return tariff and must have the supply and return sensors
CONF_HEAT_SOURCE = "heat_source"
SOURCE_DISTRICT = "district_heating"
SOURCE_GAS = "gas_boiler"
SOURCE_HEAT_PUMP = "heat_pump"
SOURCE_BOILER = "boiler"  # oil, wood, pellets: often only the thermostats can be controlled
HEAT_SOURCES = (SOURCE_DISTRICT, SOURCE_GAS, SOURCE_HEAT_PUMP, SOURCE_BOILER)
# what to control for a new source while the return limit, which only district heating has, is chosen
SOURCE_CONTROL = {SOURCE_GAS: CONTROL_SUPPLY, SOURCE_HEAT_PUMP: CONTROL_SUPPLY, SOURCE_BOILER: CONTROL_NONE}
# kWh of heat from a unit on the meter (m³ gas, litre oil, kWh power), and the price of that unit
CONF_HEAT_PER_UNIT = "heat_per_unit"
CONF_FUEL_PRICE = "fuel_price"
# control of the heating plant (plant_control.py), each off by default: the controller's own limit after the advice, and a
# boiler's relay with its shortest run and pause (min) and what it is left at when Degree Dealer stops
CONF_PLANT_CONTROL = "plant_control"
CONF_BOILER = "boiler_entity_id"
CONF_BOILER_CONTROL = "boiler_control"
CONF_BOILER_RUN = "boiler_run_minutes"
CONF_BOILER_PAUSE = "boiler_pause_minutes"
CONF_BOILER_FALLBACK = "boiler_fallback"
FALLBACK_ON = "on"
FALLBACKS = (FALLBACK_ON, "off")
BOILER_KEYS = (CONF_BOILER_CONTROL, CONF_BOILER_RUN, CONF_BOILER_PAUSE, CONF_BOILER_FALLBACK)
HEAT_PER_UNIT = {SOURCE_GAS: 10.5, SOURCE_HEAT_PUMP: 3.0, SOURCE_BOILER: 8.5}
# the share of the heat put back after a setback that is lost: hotter water lowers a heat pump's efficiency and a
# condensing boiler's gain
RECOVERY_LOSS = {SOURCE_GAS: 0.05, SOURCE_HEAT_PUMP: 0.15}

# Meter data
CONF_HEAT_ENERGY = "heat_energy_entity_id"
CONF_METER_LAG = "meter_lag_days"
CONF_EXPECTED_RETURN = "expected_return_entity_id"
# the utility's motivation tariff on the year's return (Dansk Fjernvarme's sensor)
CONF_RETURN_TARIFF = "return_tariff_entity_id"
CONF_TARGET_RETURN = "target_return_temperature"

# Economy and setback
CONF_HEAT_PRICE = "heat_price"
CONF_RETURN_PENALTY = "return_penalty"
CONF_RECOVERY_RETURN_RISE = "recovery_return_rise"
CONF_MIN_SAVING = "min_saving"
CONF_MIN_ROOM_TEMP = "min_room_temperature"
CONF_MAX_SETBACK = "max_setback"
# cold snap (cold.py): a cold spell coming (or outdoors now) at or below this limit holds the setback back
# by at most the setback below the day temperature; off by default
CONF_COLD_SNAP = "cold_snap"
CONF_COLD_SNAP_TEMPERATURE = "cold_snap_temperature"
CONF_COLD_SNAP_SETBACK = "cold_snap_setback"
# mould: temperature factor of the coldest surface of a room (mould.SURFACE_FACTOR)
CONF_SURFACE_FACTOR = "surface_temperature_factor"
# the night's times by weekday are options too (night_keys), set by the time entities; these two hold for a day
# without its own (saved by an earlier version)
CONF_NIGHT_START = "night_start"
CONF_NIGHT_END = "night_end"
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
NIGHT_KEYS = tuple(f"{key}_{day}" for day in WEEKDAYS for key in (CONF_NIGHT_START, CONF_NIGHT_END))
# the weekly plan's base temperatures, by weekday too (these three hold for a day without its own), and the periods
# of a day the house is expected to be empty: {weekday: [["08:00", "15:30"], ...]}
CONF_DAY_TEMPERATURE = "day_temperature"
CONF_NIGHT_TEMPERATURE = "night_temperature"
CONF_AWAY_TEMPERATURE = "away_temperature"
CONF_AWAY_PERIODS = "away_periods"
TEMPERATURE_KEYS = tuple(
    f"{key}_{day}" for day in WEEKDAYS for key in (CONF_DAY_TEMPERATURE, CONF_NIGHT_TEMPERATURE, CONF_AWAY_TEMPERATURE)
)
WEEK_KEYS = (*NIGHT_KEYS, *TEMPERATURE_KEYS, CONF_AWAY_PERIODS)
# the night of rooms under control: always the plan's night temperature, or only as deep as pays (never below it)
CONF_NIGHT_MODE = "night_mode"
NIGHT_PLAN = "plan"
NIGHT_ECONOMY = "economy"
NIGHT_MODES = (NIGHT_PLAN, NIGHT_ECONOMY)
CONF_MANUAL_UA = "manual_heat_loss_coefficient"
# a room within this margin below its setpoint has reached it; further below it is cold
CONF_SETPOINT_MARGIN = "setpoint_margin"
# the year's aconto (money per month, 0: none) and the fixed charges per year it covers (the
# subscription, the power charge, ...), for the settlement of the year (return_excess sensor)
CONF_ACONTO_PER_MONTH = "aconto_per_month"
CONF_FIXED_CHARGES_PER_YEAR = "fixed_charges_per_year"
# the price of power for the extra heat sources; without it BattMind's prices are used
CONF_POWER_PRICE = "power_price_entity_id"

PLANT_KEYS = (
    CONF_HEAT_SOURCE,
    CONF_BOILER,
    CONF_SUPPLY,
    CONF_RETURN,
    CONF_OUTDOOR,
    CONF_WEATHER,
    CONF_SUN,
    CONF_CONTROL_MODE,
    CONF_SUPPLY_REFERENCE,
    CONF_SUPPLY_MIN,
    CONF_SUPPLY_MAX,
    CONF_RETURN_LIMIT,
    CONF_RETURN_LIMIT_MIN,
    CONF_RETURN_LIMIT_MAX,
)
METER_KEYS = (CONF_HEAT_ENERGY, CONF_HEAT_PER_UNIT, CONF_METER_LAG, CONF_EXPECTED_RETURN, CONF_RETURN_TARIFF, CONF_TARGET_RETURN)
ECONOMY_KEYS = (
    CONF_HEAT_PRICE,
    CONF_RETURN_PENALTY,
    CONF_RECOVERY_RETURN_RISE,
    CONF_MIN_SAVING,
    CONF_MIN_ROOM_TEMP,
    CONF_SURFACE_FACTOR,
    CONF_MAX_SETBACK,
    CONF_MANUAL_UA,
    CONF_SETPOINT_MARGIN,
    CONF_ACONTO_PER_MONTH,
    CONF_FIXED_CHARGES_PER_YEAR,
    CONF_FUEL_PRICE,
)
# the settings that only some heat sources have
SOURCE_SETTINGS = {
    CONF_HEAT_PRICE: (SOURCE_DISTRICT,),
    CONF_RETURN_PENALTY: (SOURCE_DISTRICT,),
    CONF_RECOVERY_RETURN_RISE: (SOURCE_DISTRICT,),
    CONF_TARGET_RETURN: (SOURCE_DISTRICT, SOURCE_GAS),
    CONF_FUEL_PRICE: (SOURCE_GAS, SOURCE_HEAT_PUMP, SOURCE_BOILER),
    CONF_HEAT_PER_UNIT: (SOURCE_GAS, SOURCE_HEAT_PUMP, SOURCE_BOILER),
}

# Thermostat control (controller.py)
CONF_RECOVERY_MODE = "recovery_mode"
CONF_REGULATION = "room_regulation"
CONF_PRESENCE = "presence_entity_id"
CONF_HOLIDAY_TEMPERATURE = "holiday_temperature"
# the options of the plan and its automation (the dashboard's Automation section)
CONF_PREHEAT = "preheat"
CONF_EARLY_STOP = "early_stop"
CONF_SUMMER_STOP = "summer_stop"
CONF_SUMMER_TEMPERATURE = "summer_temperature"
CONF_DROP_LOWERS = "window_drop_lowers"
CONF_EXERCISE = "valve_exercise"
CONF_BOOST_RAISE = "boost_raise"
CONF_BOOST_MINUTES = "boost_minutes"
CONF_OVERRIDE_MODE = "override_mode"
CONF_OVERRIDE_HOURS = "override_hours"
# the way home: a sensor with the distance to the house (Proximity), and from where heating starts (km)
CONF_DISTANCE = "distance_entity_id"
CONF_HOME_DISTANCE = "home_distance"
# heat up before the time somebody is usually back (returns.py)
CONF_LEARN_RETURN = "learn_return"
# a workday sensor (on: a workday), and the weekday whose weekly plan a day off follows
CONF_WORKDAY = "workday_entity_id"
CONF_DAY_OFF_PLAN = "day_off_plan"
DAY_OFF_PLANS = ("sunday", "saturday")
AUTOMATION_KEYS = (
    CONF_PREHEAT,
    CONF_EARLY_STOP,
    CONF_SUMMER_STOP,
    CONF_SUMMER_TEMPERATURE,
    CONF_DROP_LOWERS,
    CONF_EXERCISE,
    CONF_BOOST_RAISE,
    CONF_BOOST_MINUTES,
    CONF_OVERRIDE_MODE,
    CONF_OVERRIDE_HOURS,
    CONF_DISTANCE,
    CONF_HOME_DISTANCE,
    CONF_LEARN_RETURN,
    CONF_WORKDAY,
    CONF_DAY_OFF_PLAN,
)
# the extra heat sources: whether they are used, how much cheaper they must be (%), the longest run and the pause
# after it (min), the room temperature they stop at, and whether the house battery is held while they run
CONF_HEATERS = "extra_heater"
CONF_HEATER_MARGIN = "heater_margin"
CONF_HEATER_RUN = "heater_run_minutes"
CONF_HEATER_PAUSE = "heater_pause_minutes"
CONF_HEATER_MAX_TEMPERATURE = "heater_max_temperature"
CONF_HEATER_HOLD = "heater_hold_battery"
HEATER_KEYS = (CONF_HEATERS, CONF_HEATER_MARGIN, CONF_HEATER_RUN, CONF_HEATER_PAUSE, CONF_HEATER_MAX_TEMPERATURE, CONF_HEATER_HOLD)
# messages (notifier.py): a notify entity or an action such as notify.mobile_app_phone; none: nothing is sent
CONF_NOTIFY = "notify_target"
CONF_NOTIFY_PROBLEMS = "notify_problems"
CONF_WEEKLY_REPORT = "weekly_report"
MESSAGE_KEYS = (CONF_NOTIFY, CONF_NOTIFY_PROBLEMS, CONF_WEEKLY_REPORT)
# settings that are also entities on the dashboard: a change applies at once, without a reload
LIVE_KEYS = (
    *ECONOMY_KEYS,
    CONF_PLANT_CONTROL,
    *BOILER_KEYS,
    CONF_COLD_SNAP,
    CONF_COLD_SNAP_TEMPERATURE,
    CONF_COLD_SNAP_SETBACK,
    CONF_NIGHT_START,
    CONF_NIGHT_END,
    *WEEK_KEYS,
    CONF_NIGHT_MODE,
    *AUTOMATION_KEYS,
    *HEATER_KEYS,
    CONF_POWER_PRICE,
    *MESSAGE_KEYS,
    CONF_RECOVERY_MODE,
    CONF_REGULATION,
    CONF_PRESENCE,
    CONF_HOLIDAY_TEMPERATURE,
    CONF_TARGET_RETURN,
    CONF_SUPPLY_MIN,
    CONF_SUPPLY_MAX,
    CONF_RETURN_LIMIT_MIN,
    CONF_RETURN_LIMIT_MAX,
)
# the settings page's control step: who lives here. The rest of the control is on the dashboard only
CONTROL_KEYS = (CONF_PRESENCE,)

# the limits of a control mode are shown only in that mode, as under Configure
LIMIT_MODES = {
    CONF_RETURN_LIMIT_MIN: CONTROL_RETURN,
    CONF_RETURN_LIMIT_MAX: CONTROL_RETURN,
    CONF_SUPPLY_MIN: CONTROL_SUPPLY,
    CONF_SUPPLY_MAX: CONTROL_SUPPLY,
}

# Sidebar dashboard
CONF_DASHBOARD = "dashboard"

# used until the heat-up rate of the rooms has been learnt
DEFAULT_HEAT_UP_RATE = 1.0  # K/h


def heat_per_unit(options: dict[str, Any]) -> float:
    """The kWh of heat a unit on the meter gives: 1 for district heating, whose meter counts heat, and until it is entered
    (a guess of 3 or 10 would make the heat and the savings that much larger for a meter that counts heat)."""
    if options.get(CONF_HEAT_SOURCE, SOURCE_DISTRICT) == SOURCE_DISTRICT:
        return 1.0
    return float(options.get(CONF_HEAT_PER_UNIT) or 1.0)


def heat_price(options: dict[str, Any]) -> float:
    """The price of a kWh of heat in the rooms. A fuel's comes from the price of its unit."""
    district = options.get(CONF_HEAT_SOURCE, SOURCE_DISTRICT) == SOURCE_DISTRICT
    if district or options.get(CONF_FUEL_PRICE) is None or not options.get(CONF_HEAT_PER_UNIT):
        return float(options[CONF_HEAT_PRICE])
    return float(options[CONF_FUEL_PRICE]) / heat_per_unit(options)


def source_options(options: dict[str, Any]) -> dict[str, Any]:
    """The options in use: without a return tariff and a return limit for a heat source that has none, though they are
    still stored."""
    source = options.get(CONF_HEAT_SOURCE, SOURCE_DISTRICT)
    if source == SOURCE_DISTRICT:
        return {key: value for key, value in options.items() if key != CONF_BOILER}
    hidden = (CONF_RETURN_TARIFF, CONF_EXPECTED_RETURN)
    used = {**{key: value for key, value in options.items() if key not in hidden}, CONF_RETURN_PENALTY: 0.0}
    if used.get(CONF_CONTROL_MODE) == CONTROL_RETURN:
        used[CONF_CONTROL_MODE] = SOURCE_CONTROL[source]
    return used


def presence_entities(options: dict[str, Any]) -> list[str]:
    """The entities that say who is home (one alone was stored by an earlier version)."""
    chosen = options.get(CONF_PRESENCE) or []
    return [chosen] if isinstance(chosen, str) else list(chosen)


def night_times(options: dict[str, Any]) -> tuple[tuple[time, ...], tuple[time, ...]]:
    """When the night starts and ends on each weekday, Monday first."""
    starts, ends = (
        tuple(time.fromisoformat(options.get(f"{key}_{day}") or options[key]) for day in WEEKDAYS)
        for key in (CONF_NIGHT_START, CONF_NIGHT_END)
    )
    return starts, ends


def default_options() -> dict[str, Any]:
    """Options with a default value (entity ids have none)."""
    return {
        CONF_HEAT_SOURCE: SOURCE_DISTRICT,
        CONF_CONTROL_MODE: CONTROL_RETURN,
        CONF_PLANT_CONTROL: False,
        CONF_BOILER_CONTROL: False,
        CONF_BOILER_RUN: 10,
        CONF_BOILER_PAUSE: 10,
        CONF_BOILER_FALLBACK: FALLBACK_ON,
        CONF_SUPPLY_MIN: 20.0,
        CONF_SUPPLY_MAX: 80.0,
        CONF_RETURN_LIMIT_MIN: 20.0,
        CONF_RETURN_LIMIT_MAX: 60.0,
        CONF_ROOMS: [],
        CONF_METER_LAG: 0,
        CONF_TARGET_RETURN: 35.0,
        CONF_HEAT_PRICE: 0.75,
        CONF_RETURN_PENALTY: 0.0,
        CONF_RECOVERY_RETURN_RISE: 3.0,
        CONF_MIN_SAVING: 1.0,
        CONF_MIN_ROOM_TEMP: 16.0,
        CONF_SURFACE_FACTOR: 0.7,
        CONF_MAX_SETBACK: 4.0,
        CONF_COLD_SNAP: False,
        CONF_COLD_SNAP_TEMPERATURE: -8.0,
        CONF_COLD_SNAP_SETBACK: 1.0,
        CONF_NIGHT_START: "22:00:00",
        CONF_NIGHT_END: "06:00:00",
        CONF_MANUAL_UA: 0.0,
        CONF_SETPOINT_MARGIN: 0.3,
        CONF_ACONTO_PER_MONTH: 0.0,
        CONF_FIXED_CHARGES_PER_YEAR: 0.0,
        CONF_RECOVERY_MODE: "steps",
        CONF_REGULATION: True,
        CONF_DAY_TEMPERATURE: 21.0,
        CONF_NIGHT_TEMPERATURE: 18.0,
        CONF_AWAY_TEMPERATURE: 18.0,
        CONF_NIGHT_MODE: NIGHT_PLAN,
        CONF_HOLIDAY_TEMPERATURE: 16.0,
        CONF_PREHEAT: False,
        CONF_EARLY_STOP: False,
        CONF_SUMMER_STOP: False,
        CONF_SUMMER_TEMPERATURE: 17.0,
        CONF_DROP_LOWERS: False,
        CONF_EXERCISE: False,
        CONF_BOOST_RAISE: 2.0,
        CONF_BOOST_MINUTES: 60,
        CONF_OVERRIDE_MODE: "next_change",
        CONF_OVERRIDE_HOURS: 3.0,
        CONF_HOME_DISTANCE: 10.0,
        CONF_LEARN_RETURN: False,
        CONF_DAY_OFF_PLAN: "sunday",
        CONF_HEATERS: False,
        CONF_HEATER_MARGIN: 5.0,
        CONF_HEATER_RUN: 60.0,
        CONF_HEATER_PAUSE: 60.0,
        CONF_HEATER_MAX_TEMPERATURE: 23.5,
        CONF_HEATER_HOLD: True,
        CONF_NOTIFY_PROBLEMS: True,
        CONF_WEEKLY_REPORT: True,
        CONF_DASHBOARD: True,
    }
