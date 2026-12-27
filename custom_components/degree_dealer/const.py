"""Constants for Degree Dealer."""
from __future__ import annotations

from datetime import timedelta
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
# (missing in rooms saved before it existed: yes), and the room's weekly schedule helper
ROOM_CONTROL = "control_thermostats"
ROOM_SCHEDULE = "schedule_entity_id"
ROOM_ENTITY_KEYS = (ROOM_CLIMATES, ROOM_TEMPERATURES, ROOM_VALVES, ROOM_OPENINGS, ROOM_MOTION, ROOM_HUMIDITY)
# a room counts as occupied this long after the last motion
OCCUPIED_MINUTES = 30
# a window or door counts as open once it has been open this long: a door opened for a few
# seconds as someone passes must not void a night's learning (the states are read every 5 minutes)
OPENING_MIN_OPEN = timedelta(minutes=3)

# Weather forecast for the night's outdoor temperature (the weather entity's hourly forecast)
FORECAST_REFRESH = timedelta(minutes=30)
# a forecast read longer ago than this is not used (the current outdoor temperature is)
FORECAST_MAX_AGE = timedelta(hours=3)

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
# mould: temperature factor of the coldest surface of a room (mould.SURFACE_FACTOR)
CONF_SURFACE_FACTOR = "surface_temperature_factor"
CONF_NIGHT_START = "night_start"
CONF_NIGHT_END = "night_end"
CONF_MANUAL_UA = "manual_heat_loss_coefficient"
# a room within this margin below its setpoint has reached it; further below it is cold
CONF_SETPOINT_MARGIN = "setpoint_margin"
# the year's aconto (money per month, 0: none) and the fixed charges per year it covers (the
# subscription, the power charge, ...), for the settlement of the year (return_excess sensor)
CONF_ACONTO_PER_MONTH = "aconto_per_month"
CONF_FIXED_CHARGES_PER_YEAR = "fixed_charges_per_year"

PLANT_KEYS = (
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
METER_KEYS = (CONF_HEAT_ENERGY, CONF_METER_LAG, CONF_EXPECTED_RETURN, CONF_RETURN_TARIFF, CONF_TARGET_RETURN)
ECONOMY_KEYS = (
    CONF_HEAT_PRICE,
    CONF_RETURN_PENALTY,
    CONF_RECOVERY_RETURN_RISE,
    CONF_MIN_SAVING,
    CONF_MIN_ROOM_TEMP,
    CONF_SURFACE_FACTOR,
    CONF_MAX_SETBACK,
    CONF_NIGHT_START,
    CONF_NIGHT_END,
    CONF_MANUAL_UA,
    CONF_SETPOINT_MARGIN,
    CONF_ACONTO_PER_MONTH,
    CONF_FIXED_CHARGES_PER_YEAR,
)

# Thermostat control (controller.py)
CONF_RECOVERY_MODE = "recovery_mode"
CONF_REGULATION = "room_regulation"
CONF_PRESENCE = "presence_entity_id"
CONF_AWAY_TEMPERATURE = "away_temperature"
CONF_HOLIDAY_TEMPERATURE = "holiday_temperature"
# settings that are also entities on the dashboard: a change applies at once, without a reload
LIVE_KEYS = (
    *ECONOMY_KEYS,
    CONF_RECOVERY_MODE,
    CONF_REGULATION,
    CONF_PRESENCE,
    CONF_AWAY_TEMPERATURE,
    CONF_HOLIDAY_TEMPERATURE,
    CONF_TARGET_RETURN,
    CONF_SUPPLY_MIN,
    CONF_SUPPLY_MAX,
    CONF_RETURN_LIMIT_MIN,
    CONF_RETURN_LIMIT_MAX,
)
CONTROL_KEYS = (CONF_RECOVERY_MODE, CONF_REGULATION, CONF_PRESENCE, CONF_AWAY_TEMPERATURE, CONF_HOLIDAY_TEMPERATURE)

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


def default_options() -> dict[str, Any]:
    """Options with a default value (entity ids have none)."""
    return {
        CONF_CONTROL_MODE: CONTROL_RETURN,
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
        CONF_NIGHT_START: "22:00:00",
        CONF_NIGHT_END: "06:00:00",
        CONF_MANUAL_UA: 0.0,
        CONF_SETPOINT_MARGIN: 0.3,
        CONF_ACONTO_PER_MONTH: 0.0,
        CONF_FIXED_CHARGES_PER_YEAR: 0.0,
        CONF_RECOVERY_MODE: "steps",
        CONF_REGULATION: True,
        CONF_AWAY_TEMPERATURE: 18.0,
        CONF_HOLIDAY_TEMPERATURE: 16.0,
        CONF_DASHBOARD: True,
    }
