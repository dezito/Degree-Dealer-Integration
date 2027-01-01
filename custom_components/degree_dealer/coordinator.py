"""Reads the heating entities, learns the house and calculates the advice every 5 minutes.

Reading (``snapshot``) and learning (``learn``) take a state getter, so the same code learns
from the live states and from recorded history (history.py).
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
import asyncio
from datetime import date, datetime, timedelta
import logging
import math
import re
from statistics import median
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.components.weather.const import (
    ATTR_FORECAST_TEMP,
    ATTR_FORECAST_TIME,
    DOMAIN as WEATHER_DOMAIN,
    WeatherEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_SUPPORTED_FEATURES,
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar, entity_registry as er, issue_registry as ir
from homeassistant.helpers.issue_registry import IssueSeverity, async_create_issue, async_delete_issue
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    CONF_ACONTO_PER_MONTH,
    CONF_COLD_SNAP,
    CONF_COLD_SNAP_SETBACK,
    CONF_COLD_SNAP_TEMPERATURE,
    CONF_CONTROL_MODE,
    CONF_EXPECTED_RETURN,
    CONF_FIXED_CHARGES_PER_YEAR,
    CONF_HEAT_ENERGY,
    CONF_HEAT_SOURCE,
    CONF_MANUAL_UA,
    CONF_MAX_SETBACK,
    CONF_METER_LAG,
    CONF_MIN_ROOM_TEMP,
    CONF_SURFACE_FACTOR,
    CONF_MIN_SAVING,
    CONF_NIGHT_MODE,
    CONF_OUTDOOR,
    CONF_PREHEAT,
    CONF_RECOVERY_RETURN_RISE,
    CONF_RECOVERY_MODE,
    CONF_RETURN,
    CONF_RETURN_LIMIT,
    CONF_RETURN_LIMIT_MAX,
    CONF_RETURN_LIMIT_MIN,
    CONF_RETURN_PENALTY,
    CONF_ROOMS,
    CONF_SETPOINT_MARGIN,
    CONF_SUPPLY,
    CONF_SUPPLY_MAX,
    CONF_SUPPLY_MIN,
    CONF_SUPPLY_REFERENCE,
    CONF_TARGET_RETURN,
    CONF_RETURN_TARIFF,
    CONF_SUN,
    CONF_SUMMER_STOP,
    CONF_SUMMER_TEMPERATURE,
    CONF_WEATHER,
    CONTROL_RETURN,
    CONTROL_SUPPLY,
    RECOVERY_LOSS,
    SOURCE_DISTRICT,
    SOURCE_SETTINGS,
    CONF_HEAT_PER_UNIT,
    heat_per_unit,
    heat_price,
    source_options,
    DEFAULT_HEAT_UP_RATE,
    DOMAIN,
    FORECAST_MAX_AGE,
    FORECAST_REFRESH,
    NIGHT_PLAN,
    OCCUPIED_MINUTES,
    REPLAY_AGAIN_MAX_DAYS,
    ROOM_AREA,
    ROOM_CLIMATES,
    ROOM_EXCLUDE,
    ROOM_HEATER,
    ROOM_HUMIDITY,
    ROOM_MOTION,
    ROOM_OPENINGS,
    ROOM_TEMPERATURES,
    SAVE_DELAY,
    STORAGE_VERSION,
    UPDATE_INTERVAL,
    default_options,
    night_times,
)
from . import comfort as comfort_measure
from .heater_control import heater_running
from .health import SUPPLY_HOT, airing, leak_known, learning_state, parse, slower, suggest, uses_more, valve_faults, water
from .open_window import OpenWindow, follow
from .cold import cold_spell, coldest_forecast
from .controller import SENSOR_SILENT, ThermostatController, controlled_rooms, room_unique_id
from .house_sensors import GONE_AFTER, fault, gone_after
from .temperature_units import CELSIUS, temperature_unit
from .control import ARRIVAL_GRACE, MODE_HOLIDAY
from .llm_state import ChangeState
try:  # the AI tools never stop the coordinator: a failed import is logged, and no snapshot is published
    from .llm_tools import build_snapshot as _build_llm_snapshot
except Exception:  # noqa: BLE001
    logging.getLogger(__name__).exception("Could not import the Degree Dealer AI tools")
    _build_llm_snapshot = None
from .notifier import Notifier
from .valves import percent, valve_readers
from .weekly import house_plan, level_at, next_change, night_base
from .earlier import assumed_day
from .learning import DROP_SETPOINT_MIN, HEATER_SHARE_MAX, HEATING_LIMIT, HouseLearner, day_setpoint, whole_day
from .openings import OpeningMemory
from .outlook import HOURS as OUTLOOK_HOURS
from .mould import EVENING_MARGIN, MEAN_HOURS as HUMIDITY_MEAN_HOURS, night_min_temperature, plausible_humidity, room_mould
from .savings import FROST_MAX, SLOW_TIME_CONSTANT, TYPICAL_TIME_CONSTANT, Day, Lowering, house_lowering, metered, rough_day, saved_days, summary
from .suggestions import build as build_suggestions, heating_needed as suggestion_heating
from .solar import (
    SENSOR_STUCK,
    WEATHER_STALE,
    clear_sky_irradiance,
    clear_sky_sum,
    irradiance,
    sensor_sunshine,
    stuck,
    sun_elevation,
)
from .meters import (
    TARIFF_MAX_DATA_AGE,
    day_energy_kwh,
    energy_factor,
    energy_statistic_id,
    is_per_day_sensor,
    plausible_temperature,
    return_tariff,
)
from .model import (
    HEAT_AFTER_MAX_HOURS,
    Advice,
    HeatLossFit,
    ReturnTariff,
    RoomDemand,
    SetbackInputs,
    SetbackOption,
    advise_return_limit,
    advise_supply,
    energy_check,
    fit_heat_loss,
    fit_heat_loss_sun,
    heat_by_month,
    heat_up_hours,
    in_window,
    next_window,
    night_outdoor,
    plan_setback,
    project_year_kwh,
    recent_window,
    return_by_month,
    simulate_setback,
    tariff_charge,
)
from .nights import (
    NIGHT_TAIL,
    PLAN_FIELDS,
    PLAN_LEAD,
    TEST_DEPTHS,
    choose_test_depth,
    comfort_cap,
    depth_cap,
    depth_counts,
    finished_tests,
    two_stage_in_use,
    heat_up_rate_at,
    learnt_heat_up,
    learnt_return_rise,
    merge_nights,
    model_check,
    moved_night,
    cut_heat_up,
    night_prediction,
    recoverable_depth,
    recovery_start,
    warm_at,
)

_LOGGER = logging.getLogger(__name__)

THERMOSTAT_OFFLINE = timedelta(hours=1)
THERMOSTAT_SILENT = timedelta(hours=24)  # some only report a change
BATTERY_LOW = 20.0  # %
WARM_DAYS_MIN = 5  # days without heating that show what the hot water uses
PROGRESS_SHORT = 0.5  # K below the setpoint: nearer to it the room has little left to gain
# the kinds of problems that are also repairs (no_progress is shown on the dashboard only: a cold spell does it too)
PROBLEM_ISSUES = ("cold_radiator", "leaking_valve", "offline", "silent", "battery", "slower")
# the chosen house sensors with a repair of their own (house_sensors.py): kind -> the option that chooses it
# (the reference and the limit only in their control mode; the room sensors have one combined repair, "room")
HOUSE_SENSOR_OPTIONS = {
    "supply": CONF_SUPPLY,
    "return": CONF_RETURN,
    "outdoor": CONF_OUTDOOR,
    "meter": CONF_HEAT_ENERGY,
    "reference": CONF_SUPPLY_REFERENCE,
    "limit": CONF_RETURN_LIMIT,
}
HOUSE_SENSOR_ISSUES = tuple(f"house_sensor_{kind}" for kind in (*HOUSE_SENSOR_OPTIONS, "room"))
# the sensors named in the room repair's text, each as "Room (sensor.x)"
ROOM_SENSOR_IN_TEXT = re.compile(r"\(([a-z_]+\.[^()\s]+)\)")

HVAC_ACTION_DEMAND = {"heating": 100.0, "preheating": 100.0, "idle": 0.0, "off": 0.0}

StateGetter = Callable[[str], State | None]

# how often the heat used per day is read again from the meter's long-term statistic
STATISTIC_REFRESH = timedelta(hours=1)
STATISTIC_DAYS = 40  # recent days read on each refresh (the utility corrects them); also from 1 January
# longest wait for the weather provider's answer: a provider that hangs must not stall the advice
FORECAST_TIMEOUT = 30  # seconds


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _plain(value: Any) -> float | None:
    """A stored number, else None (a record of an older version may lack it)."""
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _heating_after(plan: dict[str, Any], now: datetime) -> bool:
    """The plan's night has ended and its heat-up after it (no preheat) runs until the plan's warm_at."""
    if not plan.get("heat_after") or not plan.get("depth") or not plan.get("recovery_start"):
        return False
    try:
        return datetime.fromisoformat(plan["end"]) <= now < datetime.fromisoformat(plan["warm_at"])
    except (KeyError, TypeError, ValueError):
        return False  # stored by another version


def _heats_after(learner: HouseLearner, now: datetime) -> bool:
    """A heat-up after the night runs: by its record, or by the stored plan when no record runs (one started late
    after a restart)."""
    return learner.heating_after(now) or (learner.heat_after_plan is not None and _heating_after(learner.heat_after_plan, now))


def _same_day_last_year(day: date) -> date:
    """The same calendar day last year (28 February for a 29 February)."""
    try:
        return day.replace(year=day.year - 1)
    except ValueError:
        return day.replace(year=day.year - 1, day=28)


def _night_curve(inputs: SetbackInputs | None, window: tuple[datetime, datetime], depth: float) -> list[list[Any]] | None:
    """The room temperature the night at this depth is predicted to follow, for the plan: [[time
    with offset, °C]] at the window's start, every half hour and at its end, heated up after the night: until warm
    again (simulate_setback).
    Worked out in real time (UTC) and shown in local time. None without a depth or the model."""
    if not depth or inputs is None:
        return None
    points: list[tuple[float, float]] = []
    simulate_setback(inputs, depth, points)
    start = window[0].astimezone(dt_util.UTC)
    return [
        [dt_util.as_local(start + timedelta(hours=hours)).isoformat(), round(temperature, 2)]
        for hours, temperature in points
    ]


def _round(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(value, digits)


# the sun's check must reach the newest days the heat loss fit has: a weather entity without cloud
# cover for longer leaves the heat loss coefficient to the fit without the sun
SUN_CHECK_MAX_LAG = timedelta(days=7)


def _sun_source(options: dict[str, Any]) -> str:
    """Where the sun comes from: a day of one source is never fitted with another's."""
    return f"sensor:{entity_id}" if (entity_id := options.get(CONF_SUN)) else "cloud"


def _sun_proven(check: dict[str, Any] | None) -> bool:
    """The energy check found the fit with the sun better on recent days (model.energy_check)."""
    sun = check.get("sun") if check else None
    if not sun or sun.get("better") is not True:
        return False
    try:
        return date.fromisoformat(sun["last_day"]) >= date.fromisoformat(check["last_day"]) - SUN_CHECK_MAX_LAG
    except (KeyError, TypeError, ValueError):
        return False


def _number(get: StateGetter, entity_id: str | None, attribute: str | None = None) -> float | None:
    if not entity_id or (state := get(entity_id)) is None:
        return None
    value = state.attributes.get(attribute) if attribute else state.state
    if value in (None, STATE_UNKNOWN, STATE_UNAVAILABLE):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None  # nan and inf are no value (the weather entity may take over)


def _energy_kwh(get: StateGetter, entity_id: str | None, per_unit: float | None = None) -> float | None:
    value = _number(get, entity_id)
    if value is None or (state := get(entity_id or "")) is None:
        return None
    factor = energy_factor(state.attributes.get(ATTR_UNIT_OF_MEASUREMENT), per_unit)
    return None if factor is None else value * factor




def weather_celsius(value: Any, unit: Any) -> float | None:
    """A temperature of a weather entity in °C, from the unit it gives (its temperature_unit).

    The house model is in °C: a value in °F would be read as a far warmer outdoor temperature (and
    scale a forecast's change). None for no number or no known temperature unit (none is not °C here).
    """
    canonical = temperature_unit(unit, missing=None)
    if value is None or isinstance(value, bool) or canonical is None:
        return None
    try:
        return TemperatureConverter.convert(float(value), canonical, CELSIUS)
    except (TypeError, ValueError):
        return None


def _celsius(get: StateGetter, entity_id: str | None, attribute: str | None = None, unit: str | None = None) -> float | None:
    """A temperature in °C: a state in the unit it gives (its unit_of_measurement), an attribute in
    unit (a climate entity's are in the system's unit).

    The house model is in °C: a sensor in °F would be read as a far warmer room or outdoors. A
    value without a unit is taken as °C, as before units were read. A unit that is no temperature
    (W, %, …) gives no value: its number is not a temperature.
    """
    value = _number(get, entity_id, attribute)
    if value is None:
        return None
    if attribute is None and (state := get(entity_id or "")) is not None:
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
    canonical = temperature_unit(unit)
    if canonical is None:
        return None
    if canonical == CELSIUS:
        return value
    return TemperatureConverter.convert(value, canonical, CELSIUS)


def parse_forecast(items: Any, unit: str) -> list[tuple[datetime, float]]:
    """(start of the hour, temperature in °C) pairs of a weather.get_forecasts answer, oldest first.

    unit: the entity's temperature_unit. Entries without a time zone, a time or a number are left
    out; one per hour.
    """
    hours: dict[datetime, float] = {}
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        moment = dt_util.parse_datetime(str(item.get(ATTR_FORECAST_TIME) or ""))
        temperature = item.get(ATTR_FORECAST_TEMP)
        if moment is None or moment.tzinfo is None:
            continue
        if (celsius := weather_celsius(temperature, unit)) is not None:
            hours[moment] = celsius
    return sorted(hours.items())


@dataclass
class RoomReading:
    """The current states of one area."""

    name: str
    temperature: float | None = None
    setpoint: float | None = None
    demand: float | None = None
    window_open: bool = False
    # the window is open only from a contact that stopped answering (openings.py): held at the lowest
    # temperature or the mould limit rather than the frost setpoint
    window_held: bool = False
    # a window or door contact on now, also one not yet open for OPENING_MIN_OPEN
    opening_on: bool = False
    # since when the first of the contacts that are on is on (open_window.py)
    opened_at: datetime | None = None
    # the sensors the temperature came from (RoomLearner.detect_drop)
    temperature_sources: list[str] = field(default_factory=list)
    # the highest minus the lowest of the room's own temperature sensors that answer (K), None with fewer than two
    # (the thermostats standing in for none are left out: a sensor is what the suggestion asks to remove)
    temperature_spread: float | None = None
    last_motion: datetime | None = None
    humidity: float | None = None
    # every thermostat that answers is off: the room is not heated, so not set back
    heating_off: bool = False
    # the highest setpoint of the thermostats that heat (one of two may heat while the other is at
    # frost: the mean is the room's setpoint, this whether the house is heated)
    setpoint_max: float | None = None
    # the least and most open of the room's valves, None unless every one of them is known (the least only
    # from valve positions: a thermostat that says "heating" does not say how open it is), what each
    # thermostat reads, and whether Degree Dealer controls the room
    valve_min: float | None = None
    valve_max: float | None = None
    thermostats: dict[str, float] = field(default_factory=dict)
    controlled: bool = False
    # the room's extra heat source gives heat now (heater_control.heater_running), whoever switched it on
    heater_on: bool = False
    # the weekly plan's day temperature in this room now, while Degree Dealer controls it (savings.py)
    day_temperature: float | None = None


@dataclass(frozen=True, slots=True)
class HumidRoom:
    """A room the coming night is judged with for mould."""

    status: RoomStatus
    vapour: float  # Pa
    day_temperature: float  # °C
    day_outdoor: float | None  # °C over the day, with a mean
    setpoint: float | None  # None: its thermostat does not answer now


@dataclass
class Snapshot:
    """Everything read at one moment."""

    outdoor: float | None
    supply: float | None
    return_temperature: float | None
    meter_kwh: float | None
    rooms: list[tuple[dict[str, Any], RoomReading]]
    # heat used per day (ISO date -> kWh) from a per-day meter sensor
    meter_days: dict[str, float] = field(default_factory=dict)
    # the sun now: W/m² (irradiance, also worked out from the weather's cloud cover) or W (solar
    # power), 0 with the sun down, None while the source has no value; where it comes from
    # (_sun_source), whether the sun is up, and the clear-sky W/m² now and summed over today's
    # samples (HouseLearner._day_sun)
    sun: float | None = None
    sun_source: str | None = None
    daylight: bool = False
    clear: float = 0.0
    clear_day: float = 0.0


@dataclass
class RoomStatus:
    area_id: str
    name: str
    temperature: float | None
    setpoint: float | None
    demand: float | None
    cold_minutes: float
    exclude: bool
    time_constant: float | None
    heat_up_rate: float | None
    window_open: bool = False
    # open by a fall of the room temperature, not by a contact (RoomLearner.detect_drop)
    window_drop: bool = False
    # how much warmer than its setpoint the room is kept (RoomLearner.setpoint_offset)
    setpoint_offset: float | None = None
    # how warm a room without a thermostat or kept unheated usually is (RoomLearner.typical_level),
    # and the hourly samples it has of the OFFSET_DAYS (None: the room counts from its setpoint)
    typical_level: float | None = None
    level_samples: int | None = None
    occupied: bool | None = None
    last_motion: datetime | None = None
    humidity: float | None = None
    fast_drop: float | None = None
    fast_time_constant: float | None = None
    slow_time_constant: float | None = None
    # mould (mould.py): % at the coldest surface now and over about a day, the day's risk, and the
    # lowest room temperature that keeps the surface below the limit in the coming night
    surface_humidity: float | None = None
    surface_humidity_mean: float | None = None
    mould_risk: str | None = None
    mould_min_temperature: float | None = None
    # health.py: what the learning measures or waits for, a stove or shower heating the room, whether
    # airing dries it now
    learning: str | None = None
    extra_heat: bool = False
    airing: dict[str, Any] | None = None
    # a window is open and has been long enough (open_window.py)
    aired: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "area_id": self.area_id,
            "name": self.name,
            "temperature": _round(self.temperature, 2),
            "setpoint": _round(self.setpoint),
            "demand": _round(self.demand),
            "cold_minutes": round(self.cold_minutes),
            "exclude_from_supply": self.exclude,
            "window_open": self.window_open,
            "window_drop": self.window_drop,
            "setpoint_offset": _round(self.setpoint_offset, 2),
            "typical_level": _round(self.typical_level, 2),
            "level_samples": self.level_samples,
            "occupied": self.occupied,
            "last_motion": self.last_motion.isoformat() if self.last_motion else None,
            "humidity": _round(self.humidity),
            "time_constant": _round(self.time_constant),
            "heat_up_rate": _round(self.heat_up_rate, 2),
            "fast_drop": _round(self.fast_drop, 2),
            "fast_time_constant": _round(self.fast_time_constant, 2),
            "slow_time_constant": _round(self.slow_time_constant),
            "surface_humidity": self.surface_humidity,
            "surface_humidity_mean": self.surface_humidity_mean,
            "mould_risk": self.mould_risk,
            "mould_min_temperature": _round(self.mould_min_temperature),
            "learning": self.learning,
            "extra_heat": self.extra_heat,
        }


@dataclass
class DegreeDealerData:
    indoor: float | None = None
    # the mean setpoint of the rooms with thermostats: the target of a controlled room, else the thermostat's setpoint
    setpoint: float | None = None
    outdoor: float | None = None
    # the outdoor temperature the night setback is worked out with: the forecast mean for the
    # night ("forecast") or, without a usable forecast, the current one ("current")
    night_outdoor: float | None = None
    night_outdoor_source: str | None = None
    supply: float | None = None
    return_temperature: float | None = None
    control_mode: str = CONTROL_RETURN
    # current value of what is controlled (reference/limit entity, else the measured value)
    advice_base: float | None = None
    rooms: list[RoomStatus] = field(default_factory=list)
    advice: Advice | None = None
    return_target: float | None = None
    return_target_source: str | None = None
    # return above target: "annual" (the year's return minus the tariff's penalty temperature)
    # or "measured" (the measured return now minus the target)
    return_excess: float | None = None
    return_excess_basis: str | None = None
    # the utility's tariff and the heat used so far in the calendar year it is settled on
    tariff: ReturnTariff | None = None
    year_kwh: float | None = None
    year_kwh_until: str | None = None  # ISO date of the newest meter day in year_kwh
    # the year's cost so far (heat, return tariff charge; a negative tariff charge is a bonus), the
    # heat of the whole year projected from last year's weather (kWh), its cost, and the aconto
    # settlement (money paid so far, the aconto of the year, and what it leaves: + back, - to pay)
    year_heat_cost: float | None = None
    year_tariff_cost: float | None = None
    year_projected_kwh: float | None = None
    year_projected_cost: float | None = None
    aconto_paid: float | None = None
    aconto_year: float | None = None
    settlement: float | None = None
    # the plant's return by month (model.return_by_month), oldest first
    return_months: list[dict[str, Any]] = field(default_factory=list)
    # the heat per degree day by month (model.heat_by_month)
    degree_months: list[dict[str, Any]] = field(default_factory=list)
    # what is wrong with the heating (health.py): {kind, area_id, room, entity_id, percent}, and the changes
    # by hand the weekly plan could make
    problems: list[dict[str, Any]] = field(default_factory=list)
    suggestions: list[dict[str, Any]] = field(default_factory=list)
    # what the user could do better, only when the data shows it (suggestions.py): {kind, ...}, the sensor Suggestions
    improvements: list[dict[str, Any]] = field(default_factory=list)
    unchecked: list[str] = field(default_factory=list)
    heat_loss: HeatLossFit | None = None
    # the fit with the sun (model.fit_heat_loss_sun) and whether the heat loss coefficient is its
    # own: only once the energy check shows it predicted the meter's days better
    heat_loss_sun: HeatLossFit | None = None
    sun_in_use: bool = False
    # what the sun of the fit is: "cloud" (worked out), "irradiance" or "power" (a sensor)
    sun_kind: str | None = None
    ua: float | None = None
    ua_source: str | None = None
    time_constant: float | None = None
    # the heat-up rate for the coming night (at its outdoor temperature), whether it was learnt,
    # and what it came from: the learnt rate, the mean outdoor temperature of its nights, the
    # change per K outdoor and where that came from (nights.heat_up_rate_at), the dead time
    heat_up_rate: float | None = None
    heat_up_rate_learnt: bool = False
    heat_up_base: float | None = None
    heat_up_outdoor: float | None = None
    heat_up_slope: float | None = None
    heat_up_slope_source: str | None = None
    # what held tonight's rate back from the slope (HeatUpTonight.limit)
    heat_up_limit: str | None = None
    dead_time: float | None = None
    fast_drop: float | None = None
    fast_time_constant: float | None = None
    slow_time_constant: float | None = None
    # mould: the worst room's day risk and surface humidity, the lowest room temperature for the
    # coming night of the room with the least to spare (its own temperature) and that room, and
    # the lowest room temperature the setback uses (house terms): the configured one, raised for
    # mould
    mould_risk: str | None = None
    mould_surface: float | None = None
    mould_room: str | None = None
    mould_min_temperature: float | None = None
    mould_min_room: str | None = None
    mould_min_area: str | None = None
    min_room_temperature: float | None = None
    mould_raised: bool = False
    # raised to comfort: rooms with a humidity but no outdoor temperature for the night
    mould_no_outdoor: bool = False
    comfort: float | None = None
    window: tuple[datetime, datetime] | None = None
    setback: SetbackOption | None = None
    setback_options: list[SetbackOption] = field(default_factory=list)
    # the model of cooling the plan uses (single: the time constant, two_stage: the fast drop and
    # the slow time constant, once the model check showed it predicts better), and the other
    # model's options, worked out alongside so the model check can compare them
    cooling_model: str = "single"
    two_stage_learnt: bool = False
    setback_shadow: list[SetbackOption] = field(default_factory=list)
    setback_missing: list[str] = field(default_factory=list)
    # the inputs the plan's model is worked out with (the night's curve is simulated from them)
    setback_inputs: SetbackInputs | None = None
    # the depth fixed for the coming night (nights.py), what the model alone would pick, the
    # deepest setback allowed, the valid nights per test depth and the return rise learnt
    night_plan: dict[str, Any] | None = None
    # what the plan would be if it were fixed now (before the night only)
    night_preview: dict[str, Any] | None = None
    # the nights after the coming one within the outlook, as they would be planned now (_later_nights)
    later_nights: list[dict[str, Any]] = field(default_factory=list)
    # the plan of the night that has ended while its heat-up after it (no preheat) runs, until its warm_at
    heat_after: dict[str, Any] | None = None
    model_best: float | None = None
    depth_cap: float | None = None
    # during a cold spell (cold.py): the deepest setback it allows, else None
    cold_setback: float | None = None
    test_counts: dict[float, int] = field(default_factory=dict)
    return_rise: float | None = None
    return_rise_learnt: bool = False
    exploring: bool = False
    last_night: dict[str, Any] | None = None
    # every night kept (learning.nights, oldest first): the sensor shows the last few
    nights: list[dict[str, Any]] = field(default_factory=list)
    # shadow mode: what the plans predicted against what the nights measured (nights.model_check),
    # and the heat loss fit against the meter's days it had not seen (model.energy_check)
    model_check: dict[str, Any] | None = None
    energy_check: dict[str, Any] | None = None
    night_running: bool = False
    # what the heat would have cost without the lower temperatures (savings.summary)
    savings: dict[str, Any] | None = None
    learning_days: int = 0
    # comfort per room and for the house, and the prediction check (comfort.summary); None until calculated
    room_comfort: dict[str, Any] | None = None
    history: dict[str, Any] = field(default_factory=dict)

    @property
    def key_demand(self) -> float | None:
        """Valve demand of the most demanding room, also when there is no advice (control mode none)."""
        if self.advice:
            return self.advice.key_demand
        demands = [room.demand for room in self.rooms if not room.exclude and room.demand is not None]
        return round(max(demands), 1) if demands else None


class DegreeDealerCoordinator(DataUpdateCoordinator[DegreeDealerData]):
    """One Degree Dealer instance (one heating plant)."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=UPDATE_INTERVAL, config_entry=entry)
        self.entry = entry
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self.learner = HouseLearner()
        self.control = ThermostatController(hass, self)
        self.notifier = Notifier(hass, self)
        # the options the entry was set up with (__init__._async_options_changed)
        self.loaded_options = self.options
        self._snapshot: Snapshot | None = None
        # since when each thermostat has not answered
        self._offline_since: dict[str, datetime] = {}
        # the rooms with an open window (open_window.py)
        self._open_windows: dict[str, OpenWindow] = {}
        self._usual_known: Any = None  # what _usual_days was worked out from
        self._usual_days: dict[tuple[date, float], dict[str, float] | None] = {}
        # the heat price and every metered day data.savings is made from, unrounded (history_export.py); not in the
        # data: up to three years of days, which the diagnostics would copy
        self.saving_days: tuple[float, list[Day]] = (0.0, [])
        # while history is replayed into a new learner, the live samples are not learnt
        self.history_running = False
        # house sensor repairs (_update_house_sensor_issues), memory only: a temperature's wait (kind -> entity, UTC start)
        self._house_sensor_waits: dict[str, tuple[str, datetime]] = {}
        # the room temperature sensors' waits (room:entity -> UTC start), memory only
        self._room_sensor_waits: dict[str, datetime] = {}
        # the previous house sensor update of this run, and the seconds a fault was seen in this run (kind -> seconds)
        self._house_sensor_last: datetime | None = None
        self._house_sensor_seen: dict[str, float] = {}
        # the meter's daily energy statistic was read (when it was, and whether it exists)
        self._statistic_read_at: datetime | None = None
        self.statistic_available = False
        # the weather entity's hourly forecast: which entity, when it was asked and when it answered
        self._forecast_entity: str | None = None
        self._forecast: list[tuple[datetime, float]] = []
        self._forecast_read_at: datetime | None = None
        self._forecast_at: datetime | None = None
        # the energy check is worked out again only when the days it is made from change
        self._energy_check_days: tuple[tuple[Any, ...], tuple[Any, ...]] | None = None
        self._energy_check_wanted: tuple[tuple[Any, ...], tuple[Any, ...]] | None = None
        self._energy_check: dict[str, Any] | None = None
        self._clear_days: dict[tuple[date, float, float], float] = {}
        self._sun_kinds: dict[str, str] = {}
        # whether a cold spell is on (cold.py); in memory, so a restart starts without it
        self._cold_on = False
        # the AI lookup tools' snapshot (llm_tools.build_snapshot), published with each listener update, and when
        # the data it is made from was calculated
        self.llm_snapshot: dict[str, Any] | None = None
        self.llm_calculated_at: datetime | None = None  # when the data was worked out
        self.llm_control_at: datetime | None = None  # when the thermostat control last finished its update
        self._llm_warned = False
        # the AI change tools' pending codes, rate limit and change log (in memory: a reload drops them)
        self.llm_control = ChangeState()

    @property
    def options(self) -> dict[str, Any]:
        return source_options({**default_options(), **self.entry.data, **self.entry.options})

    @property
    def per_unit(self) -> float | None:
        """The kWh of heat from a unit on the meter (meters.energy_factor), None for district heating and until entered."""
        options = self.options
        return None if options[CONF_HEAT_SOURCE] == SOURCE_DISTRICT or not options.get(CONF_HEAT_PER_UNIT) else heat_per_unit(options)

    async def async_load(self) -> None:
        if data := await self._store.async_load():
            self.learner = HouseLearner.from_dict(data)
        self.learner.use_meter_factor(heat_per_unit(self.options), self.options.get(CONF_HEAT_ENERGY))
        await self.control.async_load()
        await self.notifier.async_load()

    async def async_save(self) -> None:
        await self._store.async_save(self.learner.to_dict())

    async def async_remove_store(self) -> None:
        await self._store.async_remove()

    @property
    def energy_statistic(self) -> str | None:
        """The daily energy statistic of the meter (Dansk Fjernvarme), if the meter has one."""
        return energy_statistic_id(self.hass, self.options.get(CONF_HEAT_ENERGY))

    def meter_is_per_day(self) -> bool:
        """Whether the meter gives the heat of each day instead of a meter reading.

        Decided from the live sensor or remembered from earlier, never from a recorded state alone:
        its state must never be diffed like a meter reading. Another meter drops the days of the
        old one; its statistic or the history learns them again.
        """
        meter = self.options.get(CONF_HEAT_ENERGY)
        learner = self.learner
        if learner.meter_per_day and learner.meter_per_day != meter:
            learner.meter_per_day, learner.meter_days = None, {}
        if not meter:
            return False
        if learner.meter_per_day != meter and (
            self.energy_statistic is not None or is_per_day_sensor(self.hass.states.get(meter))
        ):
            learner.meter_per_day = meter
        return learner.meter_per_day == meter

    async def _async_read_statistic(self, now: datetime) -> None:
        """Read the recent days of the meter's daily energy statistic (once an hour)."""
        if self.history_running or (
            self._statistic_read_at is not None and now - self._statistic_read_at < STATISTIC_REFRESH
        ):
            return
        self._statistic_read_at = now
        statistic = self.energy_statistic if self.meter_is_per_day() else None
        if statistic is None or "recorder" not in self.hass.config.components:
            self.statistic_available = False
            return
        from .history import async_energy_days  # recorder is only imported when used

        # recent days (the utility corrects them) and the whole year (the tariff's year)
        start = min(
            dt_util.start_of_local_day(now - timedelta(days=STATISTIC_DAYS)),
            dt_util.start_of_local_day(now.replace(month=1, day=1)),
        )
        try:
            days = await async_energy_days(self.hass, statistic, start)
        except Exception:  # noqa: BLE001 - the advice must not fail because the recorder does
            _LOGGER.warning("Could not read the heat used per day from %s", statistic, exc_info=True)
            self.statistic_available = False
            return
        self.statistic_available = days is not None
        self.learner.add_meter_days({day: value * self.learner.meter_factor for day, value in (days or {}).items()})

    async def _async_read_forecast(self, now: datetime) -> None:
        """Read the weather entity's hourly forecast (every FORECAST_REFRESH).

        A failed or empty answer keeps the last forecast until it is FORECAST_MAX_AGE old; then
        the night is worked out with the current outdoor temperature again. An entity that is
        not there yet (Home Assistant starting) is looked for again at the next update.
        """
        entity_id = self.options.get(CONF_WEATHER) or None
        if entity_id != self._forecast_entity:
            self._forecast_entity, self._forecast, self._forecast_read_at, self._forecast_at = entity_id, [], None, None
        if entity_id is None or (
            self._forecast_read_at is not None and now - self._forecast_read_at < FORECAST_REFRESH
        ):
            return
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return
        try:
            features = int(state.attributes.get(ATTR_SUPPORTED_FEATURES) or 0)
        except (TypeError, ValueError):
            features = 0
        # the forecast is in the entity's unit (converted to °C); without a known unit it is none
        unit = temperature_unit(state.attributes.get("temperature_unit"), missing=None)
        if not features & WeatherEntityFeature.FORECAST_HOURLY or unit is None:
            return
        self._forecast_read_at = now
        try:
            async with asyncio.timeout(FORECAST_TIMEOUT):
                response = await self.hass.services.async_call(
                    WEATHER_DOMAIN,
                    "get_forecasts",
                    {ATTR_ENTITY_ID: entity_id, "type": "hourly"},
                    blocking=True,
                    return_response=True,
                )
        except HomeAssistantError as err:
            _LOGGER.debug("Could not read the forecast of %s: %s", entity_id, err)
            return
        except Exception:  # noqa: BLE001 - the advice must not fail because the weather provider does
            _LOGGER.debug("Could not read the forecast of %s", entity_id, exc_info=True)
            return
        answer = response.get(entity_id) if isinstance(response, dict) else None
        forecast = parse_forecast(answer.get("forecast") if isinstance(answer, dict) else None, unit)
        if forecast:
            self._forecast, self._forecast_at = forecast, now

    def night_forecast(self, start: datetime, end: datetime, now: datetime, outdoor_now: float | None) -> float | None:
        """The outdoor temperature for what is left of the night from a fresh forecast (model.night_outdoor)."""
        if self._forecast_at is None or now - self._forecast_at > FORECAST_MAX_AGE:
            return None
        return night_outdoor(self._forecast, start, end, now, outdoor_now)

    async def _async_update_data(self) -> DegreeDealerData:
        try:
            return await self._async_update_all()
        except Exception:
            await self.control.async_fail_safe()
            raise

    async def _async_update_all(self) -> DegreeDealerData:
        now = dt_util.now()
        options = self.options
        self.note_unit()
        await self._async_read_statistic(now)
        await self._async_read_forecast(now)
        # before the calculation, so the heat loss coefficient is chosen on a check of its own days
        await self._async_energy_check(self._heat_loss_input(self.learner))
        recorded = self._last_night_start()
        data = self.calculate(now)
        if self.learner.exploring and self._last_night_start() != recorded and self._tests_done(data, now):
            self._end_tests(data)
        # a day closed by this update's sample: shown now, chosen on at the next update
        if self._energy_check_wanted is not None and await self._async_energy_check(self._energy_check_wanted):
            data.energy_check = self._energy_check
        if self._snapshot is not None:
            try:
                await self.control.async_update(now, data, self._snapshot.rooms)
                self.llm_control_at = now
            except Exception:  # noqa: BLE001 - a failing control must not stop the measuring and the advice
                _LOGGER.exception("Controlling the thermostats failed")
                await self.control.async_fail_safe()
        self._store.async_delay_save(self.learner.to_dict, SAVE_DELAY)
        self._update_issues(data)
        try:
            self._update_house_sensor_issues(now)
        except Exception:  # noqa: BLE001 - an information-only repair must not stop the update or the control
            _LOGGER.exception("Checking the house sensors failed")
        if self.options != options:
            # a setting changed while the thermostats were written
            data = self.calculate(dt_util.now(), learn=False)
        if self._snapshot is not None and self.control.ready:
            self.entry.async_create_background_task(
                self.hass, self.notifier.async_update(now, data), "degree_dealer messages"
            )
        self.llm_calculated_at = now
        return data

    @callback
    def async_update_listeners(self) -> None:
        """Publish the AI tools' snapshot before the listeners are told (no I/O: only what is already worked out)."""
        self._publish_llm_snapshot()
        super().async_update_listeners()

    def _publish_llm_snapshot(self) -> None:
        now = dt_util.now()
        if _build_llm_snapshot is None:
            self.llm_snapshot = None
            return
        try:
            self.llm_snapshot = _build_llm_snapshot(
                self, self.data, now, self.llm_calculated_at, self.llm_control_at, self._llm_holiday_ending(now)
            )
        except Exception:  # noqa: BLE001 - the coordinator carries on without the AI tools' snapshot
            self.llm_snapshot = None
            if not self._llm_warned:
                self._llm_warned = True
                _LOGGER.warning("Could not publish the Degree Dealer AI tools' snapshot", exc_info=True)
            else:
                _LOGGER.debug("Could not publish the Degree Dealer AI tools' snapshot", exc_info=True)

    def _llm_holiday_ending(self, now: datetime) -> datetime | None:
        """The holiday's real end while the controller has ended the holiday early. It sets home_until to the end plus
        ARRIVAL_GRACE (controller._update_holiday), so the end is home_until less that grace. None when there is no
        such end any more: it has passed, or the holiday was cancelled by hand (that clears home_until)."""
        control = self.control
        if control.mode == MODE_HOLIDAY or control.home_until is None:
            return None
        end = control.home_until - ARRIVAL_GRACE
        return end if now < end else None

    def _heat_loss_input(self, learner: HouseLearner) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
        """The days of the heat loss fit, without and with the sun (of the source chosen now)."""
        lag = int(self.options[CONF_METER_LAG])
        return tuple(learner.heat_loss_days(lag)), tuple(learner.heat_loss_sun_days(lag, _sun_source(self.options)))

    async def _async_energy_check(self, wanted: tuple[tuple[Any, ...], tuple[Any, ...]]) -> bool:
        """Check the heat loss fits against the meter (model.energy_check) when their days changed."""
        if wanted == self._energy_check_days:
            return False
        # up to 30 fits of up to three years of days, with and without the sun: not in the event loop
        self._energy_check_days = wanted
        days, sun_days = wanted
        try:
            self._energy_check = await self.hass.async_add_executor_job(energy_check, list(days), list(sun_days))
        except Exception:  # noqa: BLE001 - a check in shadow mode must not stop the advice
            _LOGGER.warning("Could not check the heat loss fit against the meter", exc_info=True)
            self._energy_check = None
        return True

    def history_replay_pending(self) -> bool:
        """Whether this start has to learn from the recorder: the first one, or one after a replay that did not finish.

        "running" is saved while the replay runs (with the delay of the store, and when the entry unloads), so one found at
        start was cut short by a restart or a reload; "failed" and "no_recorder" (the recorder was not ready yet) can pass on the next start. Only a
        finished replay ("done") is never repeated by itself, and an unfinished one only while little has been learnt
        in total (fewer than REPLAY_AGAIN_MAX_DAYS days): the replay replaces what was learnt. The button starts it by hand at any time.
        """
        history = self.learner.history
        if isinstance(history, dict) and history.get("status") == "done":
            return False
        # a first start has learnt no days; a status that is damaged or missing with days learnt is not replayed over them
        return len(self.learner.days) < REPLAY_AGAIN_MAX_DAYS

    def settle_interrupted_history(self) -> None:
        """A stored "running" at start, with no replay that will run: it was cut short and would show "learning" for ever."""
        history = self.learner.history
        if isinstance(history, dict) and history.get("status") == "running" and not self.history_running:
            _LOGGER.warning("The last replay of the history did not finish and is not started again by itself: press Learn from history to run it")
            self.learner.history = {"status": "failed", "learnt_at": dt_util.now().isoformat()}

    async def async_learn_from_history(self) -> None:
        """Start over from everything the recorder has (runs in the background)."""
        from .history import async_learn_from_history  # recorder is only imported when used

        if self.history_running:
            return
        self.history_running = True
        self.learner.history = {"status": "running", "started_at": dt_util.now().isoformat()}
        self.async_update_listeners()
        try:
            learner = await async_learn_from_history(self.hass, self)
            if (learner.history or {}).get("status") == "no_recorder":
                # nothing was replayed (the learner is empty): what the live learner has learnt stays
                self.learner.history = learner.history
            else:
                # not learnt: the switch and tonight's plan as they are now (they can change meanwhile)
                learner.exploring, learner.night_plan = self.learner.exploring, self.learner.night_plan
                learner.heat_after_plan = self.learner.heat_after_plan
                # the units are noted live only (the replay read the states with them)
                learner.unit_changes, learner.unit_seen_at = self.learner.unit_changes, self.learner.unit_seen_at
                # a level held over a holiday longer than the recorder keeps is not in the history
                now = dt_util.now()
                levelled = {
                    room[ROOM_AREA]
                    for room in self.options[CONF_ROOMS]
                    if not room.get(ROOM_CLIMATES)
                    or ((known := self.learner.rooms.get(room[ROOM_AREA])) is not None and known.kept_unheated(now))
                }
                learner.keep_levels(self.learner, now, levelled)
                # a contact that does not answer now: its last state is the live one's
                learner.openings = self.learner.openings
                # heat-ups older than the recorder's history
                for area_id, known in self.learner.rooms.items():
                    # which thermostats sit at a radiator; what they usually read above the room is learnt again
                    learner.room(area_id).valve = {"near": list(known.valve.get("near") or [])}
                    replayed = learner.room(area_id).heat_ups
                    first = replayed[0][0] if replayed else None
                    learner.room(area_id).heat_ups = [
                        entry for entry in known.heat_ups if first is None or parse(entry[0]) < parse(first)  # type: ignore[operator]
                    ] + replayed
                # nights the live learner finished meanwhile keep their verdict
                learner.nights = merge_nights(self.learner.nights, learner.nights)
                # the night being recorded keeps the plan it had (the plan is gone after the night)
                live = self.learner.night
                if learner.night and any(night.get("start") == learner.night.get("start") for night in learner.nights):
                    learner.night = None  # finished live while the replay ran
                elif live and learner.night is None:
                    learner.night = live  # the replay could not start a record of it
                elif live and learner.night and live.get("start") == learner.night.get("start"):
                    for key in PLAN_FIELDS:
                        learner.night[key] = live.get(key)
                # the long-term statistics have no sun: a day the recorder no longer has keeps the sun
                # the live learner measured (a replayed day judges its own sun)
                live_sun = {day["date"]: day for day in self.learner.days if "sun" in day and day.get("sun_source")}
                for day in learner.days:
                    if day.get("source") == "statistics" and "sun" not in day and (measured := live_sun.get(day["date"])):
                        day["sun"], day["sun_source"] = measured["sun"], measured["sun_source"]
                # nor do they say when an extra heat source ran
                heated = {day["date"]: day["heater"] for day in self.learner.days if day.get("heater") is not None}
                for day in learner.days:
                    if day["date"] in heated:
                        day["heater"] = max(day.get("heater") or 0.0, heated[day["date"]])
                learner.keep_lowering(self.learner)
                learner.keep_comfort(self.learner)
                # the meter's observed fault time is not in the history
                learner.house_sensor_gone = self.learner.house_sensor_gone
                self.learner = learner
        except Exception:  # noqa: BLE001 - a failing history must not break live learning
            _LOGGER.exception("Learning from the history failed")
            self.learner.history = {"status": "failed", "learnt_at": dt_util.now().isoformat()}
        finally:
            self.history_running = False
        await self.async_save()
        await self.async_refresh()

    async def async_set_exploring(self, exploring: bool) -> None:
        """Switch trying setbacks on or off (from the coming night's plan on)."""
        self.learner.exploring = exploring
        if self.data is not None and self.data.window is not None:
            # only the plan is worked out again: a refresh would also take a learning sample
            self._plan_night(self.data, dt_util.now())
        await self.async_save()
        self.async_update_listeners()

    def _last_night_start(self) -> str | None:
        nights = self.learner.nights
        return nights[-1].get("start") if nights else None

    def _tests_done(self, data: DegreeDealerData, now: datetime) -> bool:
        """Nothing is left to try within what the owner set (nights.finished_tests): the largest setback, the lowest room
        temperature and, while Degree Dealer controls the thermostats, the weekly plan's night temperature, which caps every
        test (_night_choice). Both it and the comfort the night sets back from (the evening's day temperature, as
        _later_nights shifts it) differ per weekday and on special days: each night of the coming week gets its own cap,
        and the deepest counts, so a shallow night does not end the tests (a special day beyond the week is not seen).
        Without a comfort temperature it is not known."""
        if data.comfort is None:
            return False
        options = self.options
        low, largest = float(options[CONF_MIN_ROOM_TEMP]), float(options[CONF_MAX_SETBACK])
        window = next_window(now, *night_times(options))
        base = self._evening_day(window[0])  # the comfort now is the coming night's
        caps = []
        for _ in range(7):
            wished = self._wished_depth(window[0])
            if wished is None:  # the owner's own thermostats: no plan per night, the comfort now for every night
                caps.append(depth_cap(data.comfort, low, largest))
            else:
                caps.append(min(depth_cap(data.comfort + self._evening_day(window[0]) - base, low, largest), wished))
            window = next_window(window[1], *night_times(options))
        return finished_tests(self.learner.nights, max(caps))

    def _evening_day(self, start: datetime) -> float:
        """The weekly plan's day temperature the evening before a night starts."""
        return level_at(house_plan(self.options), start - timedelta(minutes=1), self.control.special_days()).day

    def _end_tests(self, data: DegreeDealerData) -> None:
        """Try setbacks off, once the night just recorded left nothing to try (checked only when a night is recorded, so
        the owner can switch it on again). The plan is not worked out again: a test fixed for tonight before the night was
        recorded (a short day between two nights) is kept, as when the owner switches off."""
        self.learner.exploring = data.exploring = False
        _LOGGER.info("Trying setbacks is done: switched off")
        self.entry.async_create_background_task(self.hass, self._async_tests_done(), "degree_dealer tests done")

    async def _async_tests_done(self) -> None:
        """Stored at once, as the switch is (a restart must not switch it on again), then the owner is told."""
        from .dashboard import dashboard_language, load_texts

        await self.async_save()

        texts = await self.hass.async_add_executor_job(load_texts, dashboard_language(self.hass.config.language))
        persistent_notification.async_create(
            self.hass,
            texts["tests_done"],
            title=texts["tests_done_title"],
            notification_id=f"{DOMAIN}_{self.entry.entry_id}_tests_done",
        )

    async def async_apply_settings(self) -> None:
        """Work everything out again with a setting changed on the dashboard, without a learning sample.
        A night already fixed keeps its plan; new times of the night move its heat-up (_plan_night)."""
        if self.data is None:
            return
        now = dt_util.now()
        self.data = self.calculate(now, learn=False)
        self.llm_calculated_at = now
        self.async_update_listeners()  # the new value at once: the thermostats can take a while
        if self._snapshot is not None:
            await self.control.async_update(now, self.data, self._snapshot.rooms)
            self.llm_control_at = now
        self.async_update_listeners()

    # -- reading ----------------------------------------------------------------------

    def _climate_unit(self, state: State) -> str:
        """The unit of a climate entity's temperatures: Home Assistant's unit when the state was
        written. A unit system changed within the recorder's days would read the old states of the
        replay in the new unit; a state not written again since the change is still in the old one."""
        return self.learner.unit_at(state.last_updated, self.hass.config.units.temperature_unit)

    def note_unit(self, since: datetime | None = None) -> None:
        """Note Home Assistant's temperature unit (at each update, and when its configuration
        changes with since, the time of that event)."""
        self.learner.note_unit(dt_util.now(), self.hass.config.units.temperature_unit, since)

    def room_climates(self) -> dict[str, str]:
        """Area -> Degree Dealer's own climate entity of each controlled room (its history has the targets)."""
        registry = er.async_get(self.hass)
        found = {
            room[ROOM_AREA]: registry.async_get_entity_id("climate", DOMAIN, room_unique_id(self.entry.entry_id, room[ROOM_AREA], "room"))
            for room in controlled_rooms(self.options)
        }
        return {area: entity_id for area, entity_id in found.items() if entity_id}

    def _recorded_target(self, get: StateGetter, entity_id: str | None) -> tuple[bool, float | None]:
        """Whether a room was under control at a moment of the history, and its target then."""
        state = get(entity_id) if entity_id else None
        if state is None:
            return False, None
        if state.state == STATE_UNAVAILABLE:
            # a restart: neither the target nor the thermostat's setpoint with its offset is known
            return self.control.enabled, None
        if not state.attributes.get("controlling"):
            return False, None
        return True, _celsius(get, entity_id, "temperature", self._climate_unit(state))

    def _room(
        self,
        get: StateGetter,
        room: dict[str, Any],
        now: datetime,
        controlled: bool = False,
        target: float | None = None,
        *,
        openings: OpeningMemory,
    ) -> RoomReading:
        """Everything in one area: mean temperature, mean setpoint, highest valve demand, windows, motion.

        controlled: Degree Dealer controls the room, target is what it should be: the setpoint of the
        learning. The thermostats' own holds the regulation's offset too. One below DROP_SETPOINT_MIN
        (a window, frost) stays: the learning knows it as that.
        """
        area = ar.async_get(self.hass).async_get_area(room[ROOM_AREA])
        reading = RoomReading(name=area.name if area else room[ROOM_AREA])
        climates = [
            state
            for entity_id in room.get(ROOM_CLIMATES, [])
            if (state := get(entity_id)) is not None and state.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE)
        ]
        heating = [state for state in climates if state.state != "off"]
        reading.heating_off = bool(climates) and not heating

        sensors = [(entity_id, value) for entity_id in room.get(ROOM_TEMPERATURES, []) if (value := _celsius(get, entity_id)) is not None]
        if len(sensors) >= 2:
            reading.temperature_spread = max(value for _, value in sensors) - min(value for _, value in sensors)
        if not sensors:
            sensors = [
                (state.entity_id, value)
                for state in climates
                if (value := _celsius(get, state.entity_id, "current_temperature", self._climate_unit(state))) is not None
            ]
        reading.temperature = _mean([value for _, value in sensors])
        reading.temperature_sources = [entity_id for entity_id, _ in sensors]
        setpoints = [
            value for state in heating if (value := _celsius(get, state.entity_id, "temperature", self._climate_unit(state))) is not None
        ]
        reading.controlled = controlled
        reading.thermostats = {
            state.entity_id: value
            for state in heating
            if (value := _celsius(get, state.entity_id, "current_temperature", self._climate_unit(state))) is not None
        }
        reading.setpoint = _mean(setpoints)
        reading.setpoint_max = max(setpoints) if setpoints else None
        if controlled and reading.setpoint is not None and reading.setpoint >= DROP_SETPOINT_MIN:
            reading.setpoint = target
            reading.setpoint_max = target if target is not None else reading.setpoint_max

        actions = [HVAC_ACTION_DEMAND.get(str(state.attributes.get("hvac_action"))) for state in heating]
        measured, wanted = valve_readers(room)
        valves = [value for entity_id in wanted if (value := percent(get(entity_id))) is not None]
        if valves and not measured and actions and not any(value is None or value > 0 for value in actions):
            valves = [0.0]  # a number that can be set is often only how far the thermostat may open: it is closed now
        if valves:
            reading.demand = min(max(max(valves), 0.0), 100.0)
            if measured and len(valves) == len(wanted) and len(valves) >= len(climates):
                reading.valve_min, reading.valve_max = min(max(min(valves), 0.0), 100.0), reading.demand
        elif climates and not heating:
            reading.demand = 0.0
        else:
            known = [value for value in actions if value is not None]
            reading.demand = max(known) if known else None
            reading.valve_max = reading.demand if len(known) == len(heating) else None

        # a contact that does not answer keeps its last known state for OPENING_KEEP (openings.py)
        contacts = []
        for entity_id in room.get(ROOM_OPENINGS, []):
            state = get(entity_id)
            # no state at all: the contact was removed (not unavailable), so it counts as closed
            contacts.append(
                openings.read(entity_id, state.state if state is not None else None, state.last_changed if state is not None else None, now)
            )
        reading.window_open = any(contact.counted for contact in contacts)
        reading.window_held = reading.window_open and not any(contact.counted and not contact.remembered for contact in contacts)
        reading.opening_on = any(contact.on for contact in contacts)
        on = [state for entity_id in room.get(ROOM_OPENINGS, []) if (state := get(entity_id)) is not None and state.state == STATE_ON]
        reading.opened_at = min((state.last_changed for state in on), default=None)
        reading.heater_on = bool(heater_running(get(room[ROOM_HEATER]))) if room.get(ROOM_HEATER) else False
        motion_states = [state for entity_id in room.get(ROOM_MOTION, []) if (state := get(entity_id))]
        if any(state.state == STATE_ON for state in motion_states):
            reading.last_motion = now
        elif motion_states:
            reading.last_motion = max(state.last_changed for state in motion_states)
        reading.humidity = _mean(
            [value for entity_id in room.get(ROOM_HUMIDITY, []) if (value := _number(get, entity_id)) is not None]
        )
        return reading

    def snapshot(self, get: StateGetter, now: datetime, live: bool = False, openings: OpeningMemory | None = None) -> Snapshot:
        """Everything read at a moment. live: the rooms' targets are the controller's own, else they
        are read from the recorded states of the rooms' climate entities. openings: the contacts' memory
        (openings.py): the learner's when live, else a new one (the history replay passes its own, moment by moment)."""
        options = self.options
        if openings is None:
            openings = self.learner.openings if live else OpeningMemory()
        targets = self.control.targets() if live else {}
        climates = {} if live else self.room_climates()

        def controlled(area_id: str) -> tuple[bool, float | None]:
            if live:
                return area_id in targets, targets.get(area_id)
            return self._recorded_target(get, climates.get(area_id))

        def read(room: dict[str, Any]) -> tuple[dict[str, Any], RoomReading]:
            area_id = room[ROOM_AREA]
            reading = self._room(get, room, now, *controlled(area_id), openings=openings)
            if reading.controlled:
                recorded = None if live else get(climates[area_id])
                reading.day_temperature = (
                    self.control.room(area_id).usual if live else _plain(recorded.attributes.get("day_temperature")) if recorded else None
                )
            return room, reading

        outdoor = _celsius(get, options.get(CONF_OUTDOOR))
        if outdoor is None and (weather_id := options.get(CONF_WEATHER)):
            weather = get(weather_id)
            # a weather entity that stopped keeps its last temperature: that is no outdoor temperature
            if weather is not None and now - weather.last_updated < WEATHER_STALE:
                outdoor = weather_celsius(weather.attributes.get("temperature"), weather.attributes.get("temperature_unit"))
        meter = options.get(CONF_HEAT_ENERGY)
        meter_state = get(meter) if meter else None
        per_day = self.meter_is_per_day() or is_per_day_sensor(meter_state)
        # the statistic is the better source: the sensor's date can belong to another day than its kWh
        meter_days = day_energy_kwh(meter_state, self.per_unit) if per_day and not self.statistic_available else {}
        return Snapshot(
            outdoor=outdoor,
            supply=_celsius(get, options.get(CONF_SUPPLY)),
            return_temperature=_celsius(get, options.get(CONF_RETURN)),
            # a sensor with dated amounts per day is not a meter reading: its state must not be diffed
            meter_kwh=None if per_day else _energy_kwh(get, meter, self.per_unit),
            rooms=[read(room) for room in options[CONF_ROOMS]],
            meter_days=meter_days,
            **self._sun(get, now),
        )

    def _sun(self, get: StateGetter, now: datetime) -> dict[str, Any]:
        """The sun now for the heat loss fit (solar.py): a solar power or irradiance sensor, else the
        weather's cloud cover. With the sun down it is 0, also while an inverter that sleeps has no value.

        By day a sensor whose value has stood still for SENSOR_STUCK, or a weather entity not updated
        for WEATHER_STALE, is no sun known (solar.stuck): a value that hangs is not the day's sun.
        """
        latitude, longitude = self.hass.config.latitude, self.hass.config.longitude
        elevation = sun_elevation(now, latitude, longitude)
        daylight = elevation > 0
        if entity_id := self.options.get(CONF_SUN):
            state = get(entity_id)
            unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) if state else None
            value, _ = sensor_sunshine(_number(get, entity_id), unit)
            if value is not None and state is not None and stuck(state.last_changed, now, SENSOR_STUCK, latitude, longitude):
                value = None
        else:
            weather_id = self.options.get(CONF_WEATHER)
            value = irradiance(now, latitude, longitude, _number(get, weather_id, "cloud_coverage"))
            weather = get(weather_id) if weather_id else None
            if value is not None and weather is not None and stuck(weather.last_updated, now, WEATHER_STALE, latitude, longitude):
                value = None
        return {
            "sun": value if daylight else 0.0,
            "sun_source": _sun_source(self.options),
            "daylight": daylight,
            "clear": clear_sky_irradiance(elevation),
            "clear_day": self._clear_day(dt_util.as_local(now).date(), latitude, longitude),
        }

    def _clear_day(self, day: date, latitude: float, longitude: float) -> float:
        """The clear-sky sun summed over the local day's samples (solar.clear_sky_sum), once per day."""
        key = (day, latitude, longitude)
        if (total := self._clear_days.get(key)) is None:
            start = dt_util.start_of_local_day(day)
            total = clear_sky_sum(start, dt_util.start_of_local_day(day + timedelta(days=1)), latitude, longitude)
            self._clear_days = {key: total}  # live and replay go forward day by day
        return total

    def _sun_kind(self) -> str | None:
        """"cloud", or what the sun sensor measures now ("power" or "irradiance"; None for another unit)."""
        if not (entity_id := self.options.get(CONF_SUN)):
            return "cloud"
        state = self.hass.states.get(entity_id)
        kind = sensor_sunshine(0.0, state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) if state else None)[1]
        if kind is not None:
            self._sun_kinds[entity_id] = kind
        # a sensor not loaded yet at start keeps what it measured
        return self._sun_kinds.get(entity_id)

    # -- learning ---------------------------------------------------------------------

    def learn(self, learner: HouseLearner, now: datetime, snapshot: Snapshot) -> None:
        options = self.options
        # a heat-up after the night (no preheat) is still the night's: its lower setpoints are not the day's
        night = in_window(now, *night_times(options)) or _heats_after(learner, now)
        margin = float(options[CONF_SETPOINT_MARGIN])
        if snapshot.meter_days:
            learner.add_meter_days(snapshot.meter_days)
            learner.meter_per_day = options.get(CONF_HEAT_ENERGY)
        setpoints: list[float] = []
        lowered_room = False
        day_values: list[float | None] = []
        lowered: list[tuple[bool, Lowering]] = []
        # a window open by a contact, or by a fall of the room temperature (also a window without a
        # contact): the room is handled the same way
        opened: dict[str, bool] = {}
        dropped: dict[str, bool] = {}
        unheated: dict[str, bool] = {}
        # a gap in the outdoor temperature does not stop the detection at once
        drop_outdoor = learner.drop_outdoor(now, snapshot.outdoor)
        # how warm a room usually is, is learnt only while the house is heated: a holiday or a
        # summer with every thermostat off or at frost would teach a colder level, which then
        # hides a window for days; meanwhile the level learnt before does not age
        # (HouseLearner.hold_levels). A house without thermostats is always taken as heated
        thermostats = [reading for room, reading in snapshot.rooms if room.get(ROOM_CLIMATES)]
        house_heated = not thermostats or any(
            not reading.heating_off and reading.setpoint_max is not None and reading.setpoint_max >= DROP_SETPOINT_MIN
            for reading in thermostats
        )
        learner.hold_levels(now, house_heated)
        for room, reading in snapshot.rooms:
            room_learner = learner.room(room[ROOM_AREA])
            if room.get(ROOM_CLIMATES):
                # off or at frost, not behind a window or door that is open
                room_learner.track_unheated(
                    now,
                    not reading.opening_on
                    and (reading.heating_off or (reading.setpoint is not None and reading.setpoint < DROP_SETPOINT_MIN)),
                )
            # a room without a thermostat, or one kept unheated, has no setpoint to count from: how
            # warm it usually is stands in for it
            unheated[room[ROOM_AREA]] = not room.get(ROOM_CLIMATES) or room_learner.kept_unheated(now)
            level = room_learner.typical_level(now) if unheated[room[ROOM_AREA]] else None
            dropped[room[ROOM_AREA]] = room_learner.detect_drop(
                now, reading.temperature, reading.temperature_sources, drop_outdoor, reading.setpoint, level
            )
            opened[room[ROOM_AREA]] = reading.window_open or dropped[room[ROOM_AREA]]
        house_tau = learner.time_constant() or TYPICAL_TIME_CONSTANT
        heaters: dict[str, bool] = {}
        for room, reading in snapshot.rooms:
            window_open = opened[room[ROOM_AREA]]
            own_sensor = bool(reading.temperature_sources) and not any(item in reading.thermostats for item in reading.temperature_sources)
            # the room's own extra heat source, and the warmth it leaves: no stove, but as little about the house
            heated = learner.room(room[ROOM_AREA]).track_heater(now, reading.heater_on)
            heaters[room[ROOM_AREA]] = heated
            extra = learner.room(room[ROOM_AREA]).track_extra_heat(
                now, reading.temperature, reading.humidity, None if heated else reading.demand, window_open, reading.temperature_sources
            ) or heated
            if learner is self.learner:
                # live only: a fault is about now, and in the history Home Assistant's own downtime looks
                # like hours in which nothing moved
                learner.room(room[ROOM_AREA]).track_valve(
                    now,
                    reading.valve_min,
                    reading.valve_max,
                    reading.thermostats,
                    reading.temperature if own_sensor and self._reporting(reading.temperature_sources, now) else None,
                    None not in (reading.temperature, reading.setpoint) and reading.temperature < reading.setpoint - margin,
                    snapshot.supply,
                    window_open,
                    snapshot.daylight or extra,
                    reading.temperature_sources,
                )
            learner.room(room[ROOM_AREA]).update(
                now,
                reading.temperature,
                reading.setpoint,
                reading.demand,
                snapshot.outdoor,
                night,
                paused=window_open,
                margin=margin,
                extra=extra,
                how=(options[CONF_RECOVERY_MODE] if learner is self.learner else "controlled") if reading.controlled else "own",
            )
            learner.room(room[ROOM_AREA]).update_humidity(
                now, reading.temperature, reading.humidity, snapshot.outdoor, paused=window_open
            )
            learner.room(room[ROOM_AREA]).track_offset(now, reading.temperature, reading.setpoint, night, paused=window_open or extra)
            if unheated[room[ROOM_AREA]] and house_heated:
                learner.room(room[ROOM_AREA]).track_level(now, reading.temperature, night, paused=window_open or extra)
            learner.room(room[ROOM_AREA]).track_day_setpoint(now, reading.setpoint, night, reading.heating_off)
            # comfort and the prediction check (comfort.py): shadow mode, judged against the room's target
            learner.room(room[ROOM_AREA]).track_comfort(
                now,
                reading.temperature,
                reading.setpoint,
                margin,
                window=window_open,
                extra=extra,
                heating_off=reading.heating_off or (reading.setpoint is not None and reading.setpoint < DROP_SETPOINT_MIN),
                outdoor=snapshot.outdoor,
                demand=reading.demand,
                tau=learner.room(room[ROOM_AREA]).time_constant or learner.time_constant(),
                spread=reading.temperature_spread,
                spread_ids=list(room.get(ROOM_TEMPERATURES) or []),
                # another room heated now: the pipes carry hot water (a room warm with its own valve closed then gets it)
                heated_elsewhere=any(
                    other[ROOM_AREA] != room[ROOM_AREA] and seen.demand is not None and seen.demand > comfort_measure.HEATING_DEMAND
                    for other, seen in snapshot.rooms
                ),
            )
            # how fast the room cools by itself: a faster fall is a window without a contact, and no saving
            tau = learner.room(room[ROOM_AREA]).time_constant or house_tau
            cooling = max(reading.temperature - snapshot.outdoor, 0.0) / tau if None not in (reading.temperature, snapshot.outdoor) else 0.0
            sample = learner.room(room[ROOM_AREA]).track_lowering(
                now, reading.temperature, reading.setpoint, reading.day_temperature, night, window_open, cooling
            )
            if reading.temperature is not None:
                lowered.append(sample)
            day_value = learner.room(room[ROOM_AREA]).day_value(now, reading.setpoint, window_open)
            if learner is self.learner and self.control.room_is_away(room[ROOM_AREA]):
                # nobody uses the room: its lower temperature is not what the house is meant to have
                lowered_room, day_value = True, self.control.room(room[ROOM_AREA]).comfort
            day_values.append(day_value)
            if reading.setpoint is not None:
                setpoints.append(reading.setpoint)
        setpoint = _mean(setpoints)
        drops = [drop for room, _ in snapshot.rooms if (drop := learner.room(room[ROOM_AREA]).setpoint_drop()) is not None]
        learner.track_setpoint(now, setpoint)
        learner.track_day_setpoint(now, day_setpoint(day_values), night)
        # a gradual heat-up passes lower setpoints on its way up: comfort is learnt once they are steady
        if setpoint is not None and not night and not lowered_room and learner.setpoint_steady(now):
            learner.update_comfort(setpoint)
        indoor = _mean([reading.temperature for _, reading in snapshot.rooms if reading.temperature is not None])
        learner.observe_night(
            now,
            recent_window(now, *night_times(options), learner.night_tail(NIGHT_TAIL)),
            indoor,
            setpoint,
            snapshot.return_temperature,
            snapshot.outdoor,
            any(opened.values()) or any(heaters.values()),
            margin,
            median(setpoints) if setpoints else None,
            {
                # a room open by a fall keeps its reading from before (as a contact that is on)
                room[ROOM_AREA]: (
                    reading.temperature,
                    reading.setpoint,
                    # one with an extra heat source on is left out of the night, as one with a window open
                    opened[room[ROOM_AREA]] or heaters[room[ROOM_AREA]],
                    reading.opening_on or dropped[room[ROOM_AREA]],
                )
                for room, reading in snapshot.rooms
            },
        )
        below = house_lowering(lowered)
        learner.add_sample(
            now,
            {
                "lowered": below[0] if below else None,
                "_regained": below[1] if below else None,
                "recovering": below[2] if below else None,
                # the share of the day an extra heat source ran: its heat is not on the meter
                "heater": float(any(reading.heater_on for _, reading in snapshot.rooms)) if any(room.get(ROOM_HEATER) for room, _ in snapshot.rooms) else None,
                # what the thermostats were set to (not one at frost or off), and how far while any was lowered
                "setpoint_mean": _mean([value for value in setpoints if value >= FROST_MAX]),
                "setpoint_drop": _mean(drops),
                "indoor": indoor,
                "outdoor": snapshot.outdoor,
                "supply": snapshot.supply,
                "return": snapshot.return_temperature,
                "sun": snapshot.sun,
                "_clear_have": snapshot.clear if snapshot.sun is not None else None,
                "_clear_day": snapshot.clear_day,
            },
            snapshot.meter_kwh,
            snapshot.sun_source,
        )

    # -- calculation ------------------------------------------------------------------

    def _reporting(self, entity_ids: list[str], now: datetime) -> bool:
        """Whether the sensors all still report: one that hangs says nothing about the room."""
        states = [self.hass.states.get(entity_id) for entity_id in entity_ids]
        return all(state is not None and now - state.last_reported <= SENSOR_SILENT for state in states)

    def _aired(self, room: dict[str, Any], reading: RoomReading, now: datetime, outdoor: float | None) -> bool:
        """Whether the room's window has been open long enough, by its contact."""
        area_id, known = room[ROOM_AREA], self._open_windows.get(room[ROOM_AREA])
        opened = None
        if reading.opening_on:  # known: also while the contact does not answer
            opened = known.opened if known is not None else reading.opened_at or now
            if not reading.window_open and reading.opened_at is not None and reading.opened_at > opened:
                known, opened = None, reading.opened_at  # closed and opened again between two updates
        moist = None
        sensors = [self.hass.states.get(entity_id) for entity_id in room.get(ROOM_HUMIDITY, [])]
        if opened is not None and sensors and all(
            state is not None and state.last_reported > opened and _number(self.hass.states.get, state.entity_id) is not None for state in sensors
        ):
            if reading.temperature is not None and plausible_humidity(reading.humidity):
                moist = water(reading.temperature, reading.humidity)  # type: ignore[arg-type]
        window = follow(known, now, opened, reading.temperature, moist, outdoor, tuple(reading.temperature_sources))
        if window is None:
            self._open_windows.pop(area_id, None)
            return False
        self._open_windows[area_id] = window
        return window.aired and reading.window_open

    @staticmethod
    def _house_problem(kind: str, percent: int | None = None) -> dict[str, Any]:
        """Something wrong with the whole house: a problem without a room."""
        return {"kind": kind, "area_id": None, "room": None, "entity_id": None, "percent": percent}

    def _no_heat(self, data: DegreeDealerData, snapshot: Snapshot) -> None:
        """Every room that wants heat gets none: told once, not once for each room."""
        heated = [
            status
            for (room, reading), status in zip(snapshot.rooms, data.rooms, strict=True)
            if room.get(ROOM_CLIMATES) and not reading.heating_off and not status.window_open and None not in (status.temperature, status.setpoint)
        ]
        cold = {status.area_id for status in heated if status.setpoint - status.temperature >= PROGRESS_SHORT}  # type: ignore[operator]
        stuck = {item["area_id"] for item in data.problems if item["kind"] == "no_progress"}
        hot = snapshot.supply is not None and data.indoor is not None and snapshot.supply >= data.indoor + SUPPLY_HOT
        if len(stuck) >= 2 and cold <= stuck and len(stuck) * 2 >= len(heated) and not hot:
            data.problems = [self._house_problem("no_heat"), *(item for item in data.problems if item["kind"] != "no_progress")]

    def _outdoor_water(self, now: datetime) -> float | None:
        """The water in the outdoor air (g/m³) from the weather entity's own temperature and humidity."""
        weather_id = self.options.get(CONF_WEATHER)
        weather = self.hass.states.get(weather_id) if weather_id else None
        if weather is None or now - weather.last_updated >= WEATHER_STALE:
            return None
        temperature = weather_celsius(weather.attributes.get("temperature"), weather.attributes.get("temperature_unit"))
        humidity = _number(self.hass.states.get, weather_id, "humidity")
        return water(temperature, humidity) if temperature is not None and plausible_humidity(humidity) else None  # type: ignore[arg-type]

    def _problems(self, data: DegreeDealerData, snapshot: Snapshot, now: datetime) -> None:
        """What is wrong with the heating, room by room, and what the user keeps changing by hand."""
        registry = er.async_get(self.hass)
        for (room, reading), status in zip(snapshot.rooms, data.rooms, strict=True):
            learner = self.learner.room(room[ROOM_AREA])

            def add(kind: str, entity_id: str | None = None, percent: int | None = None) -> None:
                data.problems.append({"kind": kind, "area_id": status.area_id, "room": status.name, "entity_id": entity_id, "percent": percent})

            climates = room.get(ROOM_CLIMATES, [])
            near = learner.valve.get("near") or []
            if climates and (
                snapshot.supply is None
                or not room.get(ROOM_TEMPERATURES)
                or not (readers := valve_readers(room))[0]
                or len(readers[1]) < len(climates)
                or any(entity_id not in near or not leak_known(learner.valve, entity_id) for entity_id in reading.thermostats)
            ):
                data.unchecked.append(status.name)
            cold = [entity_id for entity_id in valve_faults(learner.valve, "cold") if entity_id in climates]
            for entity_id in cold:
                add("cold_radiator", entity_id)
            for entity_id in valve_faults(learner.valve, "leak"):
                if entity_id in climates:
                    add("leaking_valve", entity_id)
            short = None if None in (status.temperature, status.setpoint) else status.setpoint - status.temperature  # type: ignore[operator]
            if not cold and short is not None and short >= PROGRESS_SHORT and learner.no_progress(now):
                add("no_progress")
            if (percent := slower(learner.heat_ups, now)) is not None:
                add("slower", percent=percent)
            for entity_id in climates:
                state = self.hass.states.get(entity_id)
                if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                    if now - self._offline_since.setdefault(entity_id, now) >= THERMOSTAT_OFFLINE:
                        add("offline", entity_id)
                else:
                    self._offline_since.pop(entity_id, None)
                    if now - self._last_reported(registry, state) >= THERMOSTAT_SILENT:
                        add("silent", entity_id)
                if self._battery_low(registry, entity_id):
                    add("battery", entity_id)
            controlled = self.control.rooms.get(room[ROOM_AREA])
            if controlled is not None and (hint := suggest(controlled.manual, now)) is not None:
                data.suggestions.append({"area_id": status.area_id, "room": status.name, **hint})
        self._no_heat(data, snapshot)

    def _last_reported(self, registry: er.EntityRegistry, state: State) -> datetime:
        """When the thermostat's device last reported anything: some climate entities only write a change."""
        entry = registry.async_get(state.entity_id)
        items = er.async_entries_for_device(registry, entry.device_id) if entry is not None and entry.device_id else []
        others = [other for item in items if (other := self.hass.states.get(item.entity_id)) is not None and other.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE)]
        return max(item.last_reported for item in (state, *others))

    def room_reports(self, room: dict[str, Any], now: datetime, silent: timedelta = SENSOR_SILENT) -> bool:
        """Whether a thermostat or valve of the room has reported anything lately."""
        registry = er.async_get(self.hass)
        states = [state for entity_id in (*room.get(ROOM_CLIMATES, []), *valve_readers(room)[1]) if (state := self.hass.states.get(entity_id)) is not None]
        return any(state.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE) and now - self._last_reported(registry, state) <= silent for state in states)

    def _battery_low(self, registry: er.EntityRegistry, entity_id: str) -> bool:
        """A battery entity of the thermostat's own device says it is low."""
        entry = registry.async_get(entity_id)
        if entry is None or entry.device_id is None:
            return False
        for item in er.async_entries_for_device(registry, entry.device_id):
            state = self.hass.states.get(item.entity_id)
            if state is None or state.attributes.get("device_class") != "battery":
                continue
            if item.domain == "binary_sensor" and state.state == STATE_ON:
                return True
            level = _number(self.hass.states.get, item.entity_id) if item.domain == "sensor" else None
            if level is not None and level < BATTERY_LOW:
                return True
        return False

    def _update_issues(self, data: DegreeDealerData) -> None:
        """A repair for each kind of fault that somebody must do something about."""
        for kind in PROBLEM_ISSUES:
            issue_id = f"{kind}_{self.entry.entry_id}"
            found = [item for item in data.problems if item["kind"] == kind]
            if not found:
                async_delete_issue(self.hass, DOMAIN, issue_id)
                continue
            names = {f"{item['room']} ({item['entity_id']})" if item["entity_id"] else item["room"] for item in found}
            async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=IssueSeverity.WARNING,
                translation_key=kind,
                translation_placeholders={"rooms": ", ".join(sorted(names))},
            )

    def _weather_gives_outdoor(self, now: datetime) -> bool:
        """The weather entity gives a usable temperature now: what snapshot() takes when the outdoor sensor gives none."""
        weather_id = self.options.get(CONF_WEATHER)
        weather = self.hass.states.get(weather_id) if weather_id else None
        return (
            weather is not None
            and now - weather.last_updated < WEATHER_STALE
            and weather_celsius(weather.attributes.get("temperature"), weather.attributes.get("temperature_unit")) is not None
        )

    def _update_house_sensor_issues(self, now: datetime) -> None:
        """A repair for each chosen house sensor that gives no value for a while (house_sensors.py). Information only.

        Only the meter's observed fault time is kept in the learning store (over restarts); a temperature's wait is in
        memory, so a restart starts it again. While a fault waits, the repair is neither created nor deleted: one raised
        before a restart keeps its ignore. It is deleted only when the sensor gives values again, or is not chosen (or
        not read: the meter's daily statistic).
        """
        now = dt_util.as_utc(now)
        # time counts only between two updates of this run: nothing is added while Home Assistant is off; and at most
        # two update intervals per update (a clock jump or a suspended machine is not fault time)
        step = 0.0 if self._house_sensor_last is None else max(0.0, (now - self._house_sensor_last).total_seconds())
        step = min(step, 2 * UPDATE_INTERVAL.total_seconds())
        self._house_sensor_last = now
        weather = self._weather_gives_outdoor(now)
        waits = self.learner.house_sensor_gone  # the meter's observed fault time, kept over restarts
        for kind, option in HOUSE_SENSOR_OPTIONS.items():
            issue_id = f"house_sensor_{kind}_{self.entry.entry_id}"
            entity_id = self.options.get(option)
            if kind == "meter" and self.statistic_available:
                entity_id = None  # the daily statistic gives the meter's days: its state is not read
            # the reference and the limit count only when they are a sensor and the control mode uses them
            if kind == "reference" and (self.options.get(CONF_CONTROL_MODE) != CONTROL_SUPPLY or not str(entity_id).startswith("sensor.")):
                entity_id = None
            if kind == "limit" and (self.options.get(CONF_CONTROL_MODE) != CONTROL_RETURN or not str(entity_id).startswith("sensor.")):
                entity_id = None
            found = fault(kind, self.hass.states.get(entity_id), per_unit=self.per_unit, weather=weather) if entity_id else None
            if found is None:
                waits.pop(kind, None)
                self._house_sensor_waits.pop(kind, None)
                self._house_sensor_seen.pop(kind, None)
                async_delete_issue(self.hass, DOMAIN, issue_id)
                continue
            # a repair that names another sensor is for the sensor chosen before: it goes at once (also after a reload)
            issue = ir.async_get(self.hass).async_get_issue(DOMAIN, issue_id)
            # only an active repair: one loaded after a restart as inactive has no placeholders (and keeps the ignore)
            if issue is not None and issue.active and (issue.translation_placeholders or {}).get("entity") != str(entity_id):
                async_delete_issue(self.hass, DOMAIN, issue_id)
            if kind == "meter":
                stored = waits.get(kind)
                if stored is None or stored[0] != entity_id:
                    stored = waits[kind] = [str(entity_id), 0.0]
                    self._house_sensor_seen.pop(kind, None)
                stored[1] += step
                seen = self._house_sensor_seen[kind] = self._house_sensor_seen.get(kind, 0.0) + step
                due = stored[1] >= gone_after(kind).total_seconds() and seen >= GONE_AFTER.total_seconds()
            else:
                started = self._house_sensor_waits.get(kind)
                if started is None or started[0] != entity_id:
                    started = self._house_sensor_waits[kind] = (str(entity_id), now)
                due = now - started[1] >= gone_after(kind)
            if not due:
                continue  # still waiting: neither create nor delete
            async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=IssueSeverity.WARNING,
                translation_key=f"house_sensor_{kind}",
                translation_placeholders={"entity": str(entity_id)},
            )
        self._update_room_sensor_issues(now)

    def _update_room_sensor_issues(self, now: datetime) -> None:
        """One repair for all rooms whose temperature sensors give no value for 2 hours. Information only.

        A room uses its other sensors while they work; with none left its thermostat's own temperature, which the
        regulation does not use (controller._trusted); without that it has no temperature. The waits are in memory
        (a restart starts them again). While a sensor waits the repair is neither created nor deleted, so it keeps its
        ignore; a change in the list of due sensors updates the repair, which keeps the ignore too (HA keeps it).
        """
        issue_id = f"house_sensor_room_{self.entry.entry_id}"
        areas = ar.async_get(self.hass)
        seen: set[str] = set()
        gone_now: set[str] = set()  # the sensors that give no value now, waiting or due
        due: list[tuple[str, str]] = []  # (room name, sensor) of the sensors due
        for room in self.options.get(CONF_ROOMS, []):
            area = areas.async_get_area(room[ROOM_AREA])
            name = area.name if area is not None else room[ROOM_AREA]
            for entity_id in room.get(ROOM_TEMPERATURES, []):
                key = f"{room[ROOM_AREA]}:{entity_id}"
                seen.add(key)
                if fault("room", self.hass.states.get(entity_id)) is None:
                    self._room_sensor_waits.pop(key, None)
                    continue
                gone_now.add(entity_id)
                started = self._room_sensor_waits.setdefault(key, now)
                if now - started >= gone_after("room"):
                    due.append((name, entity_id))
        for key in set(self._room_sensor_waits) - seen:
            del self._room_sensor_waits[key]
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, issue_id)
        if due:
            sensors = ", ".join(sorted(f"{name} ({entity_id})" for name, entity_id in due))
            if issue is None or not issue.active or (issue.translation_placeholders or {}).get("sensors") != sensors:
                async_create_issue(
                    self.hass,
                    DOMAIN,
                    issue_id,
                    is_fixable=False,
                    severity=IssueSeverity.WARNING,
                    translation_key="house_sensor_room",
                    translation_placeholders={"sensors": sensors},
                )
        elif issue is not None:
            # the sensors the repair lists, read from its text (so a reload keeps them): an active repair goes when none
            # of them is still gone; an inactive one (after a restart, with its ignore) stays while any sensor is gone
            listed = set(ROOM_SENSOR_IN_TEXT.findall((issue.translation_placeholders or {}).get("sensors", "")))
            if not gone_now or (issue.active and not (listed & gone_now)):
                async_delete_issue(self.hass, DOMAIN, issue_id)

    def _return_excess(self, data: DegreeDealerData, now: datetime) -> None:
        """Return above target and the tariff the setback economics are charged with.

        The tariff is settled on the year's return, so the measured return of this moment is
        only used for the sensor when the tariff is missing.
        """
        options = self.options
        learner = self.learner
        meter_days = learner.meter_days
        today = now.date().isoformat()
        if entity_id := options.get(CONF_RETURN_TARIFF):
            data.tariff = return_tariff(self.hass.states.get(entity_id))
            # its rates are remembered also when the data behind it is old: the fallback charges
            # the whole rise at the higher of them and the configured rate
            if data.tariff is not None:
                learner.last_tariff = asdict(data.tariff)
            # Dansk Fjernvarme rewrites the sensor from its cache also when its sync fails: the
            # newest day of heat (not a future one) tells whether the year's return is still current
            newest = max((day for day in meter_days if day <= today), default=None)
            if newest is None or newest < (now.date() - TARIFF_MAX_DATA_AGE).isoformat():
                data.tariff = None
        else:
            learner.last_tariff = None
        year = str(now.year)
        year_kwh = sum(value for day, value in meter_days.items() if day.startswith(year) and day <= today)
        data.year_kwh = year_kwh if year_kwh > 0 else None
        # the last day year_kwh holds: the projection predicts the days after it (meter lag, today)
        data.year_kwh_until = max((day for day in meter_days if day.startswith(year) and day <= today), default=None)
        if data.tariff is not None:
            data.return_excess = round(data.tariff.annual_return - data.tariff.penalty_temperature, 1)
            data.return_excess_basis = "annual"
        elif data.return_temperature is not None and data.return_target is not None:
            data.return_excess = round(data.return_temperature - data.return_target, 1)
            data.return_excess_basis = "measured"
        # the plant's return by month: the learnt days' mean return, weighted by the meter's kWh of the day
        data.return_months = return_by_month(
            [
                (date.fromisoformat(day["date"]), day["return"], meter_days[day["date"]])
                for day in learner.days
                if isinstance(day.get("return"), int | float) and day["date"] in meter_days
            ]
        )

    def calculate(self, now: datetime, learn: bool = True) -> DegreeDealerData:
        options = self.options
        learner = self.learner
        snapshot = self._snapshot = self.snapshot(self.hass.states.get, now, live=True)
        if learn and not self.history_running:
            self.learn(learner, now, snapshot)

        data = DegreeDealerData(
            outdoor=snapshot.outdoor,
            supply=snapshot.supply,
            return_temperature=snapshot.return_temperature,
            learning_days=len(learner.days),
            history=dict(learner.history or {}),
            nights=list(learner.nights),
        )
        temperatures: list[float] = []
        setpoints: list[float] = []
        day_values: list[float | None] = []
        factor = float(options[CONF_SURFACE_FACTOR])
        night = in_window(now, *night_times(options)) or _heats_after(learner, now)
        outdoor_water = self._outdoor_water(now)
        # the rooms the mould limit of the night is worked out with
        humid: list[HumidRoom] = []
        for room, reading in snapshot.rooms:
            area_id = room[ROOM_AREA]
            room_learner = learner.room(area_id)
            # open by a fall of the room temperature: worked out by learn (RoomLearner.detect_drop)
            dropped = room_learner.drop_open(now) and not reading.window_open
            window_open = reading.window_open or dropped
            mould = room_mould(
                reading.temperature,
                reading.humidity,
                snapshot.outdoor,
                window_open,
                room_learner.humidity_mean(now),
                factor,
                room_learner.humidity_mean(now, HUMIDITY_MEAN_HOURS),
            )
            if reading.temperature is not None:
                temperatures.append(reading.temperature)
            # a frost setpoint (a window, a stopped heating) is no temperature wished for: left out of the mean setpoint
            if reading.setpoint is not None and reading.setpoint >= FROST_MAX:
                setpoints.append(reading.setpoint)
            day_value = room_learner.day_value(now, reading.setpoint, window_open)
            if self.control.room_is_away(room[ROOM_AREA]):
                day_value = self.control.room(room[ROOM_AREA]).comfort  # as in learn()
            day_values.append(day_value)
            levelled = not room.get(ROOM_CLIMATES) or room_learner.kept_unheated(now)
            occupied = reading.last_motion is not None and (now - reading.last_motion).total_seconds() < OCCUPIED_MINUTES * 60
            data.rooms.append(
                RoomStatus(
                    area_id=area_id,
                    name=reading.name,
                    temperature=reading.temperature,
                    setpoint=reading.setpoint,
                    demand=room_learner.demand,
                    cold_minutes=room_learner.cold_minutes(now),
                    # an open window makes the valve open fully: it must not raise the supply
                    exclude=bool(room.get(ROOM_EXCLUDE)) or window_open,
                    time_constant=room_learner.time_constant,
                    heat_up_rate=room_learner.heat_up_rate,
                    window_open=window_open,
                    window_drop=dropped,
                    setpoint_offset=room_learner.setpoint_offset(now),
                    # a room without a thermostat or kept unheated: how warm it usually is (the
                    # window-drop's reference)
                    typical_level=room_learner.typical_level(now) if levelled else None,
                    level_samples=room_learner.level_count(now) if levelled else None,
                    occupied=occupied if room.get(ROOM_MOTION) else None,
                    last_motion=reading.last_motion,
                    humidity=reading.humidity,
                    fast_drop=room_learner.fast_drop,
                    fast_time_constant=room_learner.fast_time_constant,
                    slow_time_constant=room_learner.slow_time_constant,
                    surface_humidity=mould.surface_now,
                    surface_humidity_mean=mould.surface_mean,
                    mould_risk=mould.level,
                    learning=learning_state(
                        reading.temperature,
                        reading.setpoint,
                        reading.demand,
                        snapshot.outdoor,
                        night,
                        float(options[CONF_SETPOINT_MARGIN]),
                        window_open,
                        room_learner.extra_heated or reading.heater_on,
                        room_learner.cooling,
                        room_learner.heating,
                    ),
                    extra_heat=room_learner.extra_heated,
                    aired=self._aired(room, reading, now, snapshot.outdoor),
                    airing=None
                    if window_open
                    else airing(reading.temperature, reading.humidity, mould.level in ("elevated", "high"), outdoor_water),
                )
            )
            # a room without a thermostat, or with every one off, is not set back
            heated = bool(room.get(ROOM_CLIMATES)) and not reading.heating_off
            if heated and mould.vapour is not None and mould.day_temperature is not None:
                humid.append(HumidRoom(data.rooms[-1], mould.vapour, mould.day_temperature, mould.day_outdoor, reading.setpoint))
        data.room_comfort = comfort_measure.summary([(room.area_id, room.name, learner.room(room.area_id).comfort) for room in data.rooms], now)
        data.indoor = _round(_mean(temperatures), 2)
        data.setpoint = _round(_mean(setpoints), 2)
        worst = max((room for room in data.rooms if room.surface_humidity_mean is not None), key=lambda room: room.surface_humidity_mean, default=None)
        if worst is not None:
            data.mould_risk, data.mould_surface, data.mould_room = worst.mould_risk, worst.surface_humidity_mean, worst.name

        # return temperature target
        # 0.0 is how utilities show a missing value: it must not become the target
        expected = plausible_temperature(_celsius(self.hass.states.get, options.get(CONF_EXPECTED_RETURN)))
        if expected is not None:
            data.return_target, data.return_target_source = expected, "expected_return"
        elif options[CONF_HEAT_SOURCE] in SOURCE_SETTINGS[CONF_TARGET_RETURN]:
            data.return_target, data.return_target_source = float(options[CONF_TARGET_RETURN]), "configured"
        self._return_excess(data, now)

        # advice for what the controller can control, from the valves
        data.control_mode = options[CONF_CONTROL_MODE]
        self._problems(data, snapshot, now)
        faulty = {item["area_id"] for item in data.problems if item["kind"] == "cold_radiator"}
        if len(faulty) * 2 > sum(bool(room.get(ROOM_CLIMATES)) for room, _ in snapshot.rooms):
            faulty = set()  # most of the house: not the radiators, the water does not reach them
        # hotter water or a higher return limit does not help a radiator that stays cold with its valve open
        for status in data.rooms:
            status.exclude = status.exclude or status.area_id in faulty
        demands = [RoomDemand(room.name, room.demand, room.cold_minutes, room.exclude) for room in data.rooms]
        if data.control_mode == CONTROL_SUPPLY:
            reference = _celsius(self.hass.states.get, options.get(CONF_SUPPLY_REFERENCE))
            data.advice_base = reference if reference is not None else data.supply
            data.advice = advise_supply(
                data.advice_base, demands, float(options[CONF_SUPPLY_MIN]), float(options[CONF_SUPPLY_MAX])
            )
        elif data.control_mode == CONTROL_RETURN:
            limit = _celsius(self.hass.states.get, options.get(CONF_RETURN_LIMIT))
            data.advice_base = limit if limit is not None else data.return_temperature
            data.advice = advise_return_limit(
                data.advice_base,
                data.return_temperature,
                demands,
                data.return_target,
                float(options[CONF_RETURN_LIMIT_MIN]),
                float(options[CONF_RETURN_LIMIT_MAX]),
            )

        # house model
        wanted = self._heat_loss_input(learner)
        days, sun_days = wanted
        data.sun_kind = self._sun_kind()
        data.heat_loss = fit_heat_loss([(difference, energy) for _, difference, energy in days])
        data.heat_loss_sun = fit_heat_loss_sun([(difference, sun, energy) for _, difference, sun, energy in sun_days])
        # worked out in _async_update_data, outside the event loop, when the days have changed
        self._energy_check_wanted = wanted
        data.energy_check = self._energy_check
        # only a check of these very days proves the fit with the sun (not one of another learner,
        # e.g. before Learn from history, or of the days before a day closed)
        data.sun_in_use = (
            data.heat_loss_sun is not None and self._energy_check_days == wanted and _sun_proven(data.energy_check)
        )
        more = uses_more(list(sun_days) if data.sun_in_use else [(day, difference, None, energy) for day, difference, energy in days], now.date())
        if more is not None:
            data.problems.append(self._house_problem("uses_more", more))
        data.degree_months = heat_by_month(learner.heat_loss_days(int(options[CONF_METER_LAG])), max(data.heat_loss.base_kwh_per_day, 0.0) if data.heat_loss else 0.0)
        manual_ua = float(options[CONF_MANUAL_UA])
        if manual_ua > 0:
            data.ua, data.ua_source = manual_ua, "manual"
        elif data.heat_loss_sun and data.sun_in_use:
            data.ua, data.ua_source = data.heat_loss_sun.ua, "learnt_sun"
        elif data.heat_loss:
            data.ua, data.ua_source = data.heat_loss.ua, "learnt"
        data.time_constant = learner.time_constant()
        thermostat_rooms = [room for room in options[CONF_ROOMS] if room.get(ROOM_CLIMATES)]
        data.improvements = build_suggestions(
            data.ua,
            house_plan(options),
            heat_price(options),
            bool(options[CONF_SUMMER_STOP]) and self.control.summer.active,
            # the weekly plan's temperatures are what the rooms get only while the control sends them to every room
            self.control.enabled and bool(thermostat_rooms) and len(controlled_rooms(options)) == len(thermostat_rooms),
            # the heating season: the last week's outdoor mean below the summer stop's temperature (with the switch off too)
            suggestion_heating(learner.days, now.date(), options.get(CONF_SUMMER_TEMPERATURE)),
            [
                (room[ROOM_AREA], status.name, learner.room(room[ROOM_AREA]).comfort["days"], list(room.get(ROOM_TEMPERATURES) or []))
                for (room, _), status in zip(snapshot.rooms, data.rooms, strict=True)
            ],
            now.date(),
        )
        # a heat-up after the night ran in the morning (the sun, people up): not for one that must be warm by the night's end
        rated = learner.nights if self._heat_after() else [night for night in learner.nights if not night.get("heat_after")]
        heat_up = learnt_heat_up(rated, now)
        data.heat_up_rate_learnt = heat_up is not None
        data.heat_up_rate = DEFAULT_HEAT_UP_RATE
        data.fast_drop = learner.fast_drop()
        data.fast_time_constant = learner.fast_time_constant()
        data.slow_time_constant = learner.slow_time_constant()
        self._year_costs(data, now)

        # night setback economics
        self._night_inputs(data, next_window(now, *night_times(options)), now, day_values, heat_up, rated, humid, factor)
        # without a usable tariff the whole rise is charged, at the higher of the configured rate and
        # the last tariff (its rates and volume factor): the last tariff goes in without the year's
        # heat. A chosen but unusable tariff with neither is missing data
        return_penalty = float(options[CONF_RETURN_PENALTY])
        tariff, year_kwh = data.tariff, data.year_kwh
        if tariff is None and learner.last_tariff:
            try:
                tariff, year_kwh = ReturnTariff(**learner.last_tariff), None
            except TypeError:
                # stored by another version: no tariff rather than a failing update
                learner.last_tariff = None
        if options.get(CONF_RETURN_TARIFF) and tariff is None and return_penalty <= 0:
            data.setback_missing.append("return_tariff")
        # the return rise measured in recoveries replaces the configured one once enough nights had one
        configured_rise = float(options[CONF_RECOVERY_RETURN_RISE])
        learnt_rise = learnt_return_rise(learner.nights, configured_rise)
        data.return_rise_learnt = learnt_rise is not None
        data.return_rise = learnt_rise if learnt_rise is not None else configured_rise
        data.model_check = model_check(learner.nights)
        fast_drop_ratio = learner.fast_drop_ratio()
        data.two_stage_learnt = None not in (fast_drop_ratio, data.fast_time_constant, data.slow_time_constant)
        data.cooling_model = (
            "two_stage" if data.two_stage_learnt and two_stage_in_use(data.model_check.get("two_stage"), now) else "single"
        )
        self._night_economics(data, tariff, year_kwh, return_penalty, fast_drop_ratio)
        self._savings(data, now, tariff, year_kwh)
        self._cold_snap(data, now)
        self._plan_night(data, now)
        data.later_nights = self._later_nights(data, now, (day_values, heat_up, rated, humid, factor), (tariff, year_kwh, return_penalty, fast_drop_ratio))
        return data

    def _savings(self, data: DegreeDealerData, now: datetime, tariff: ReturnTariff | None, year_kwh: float | None) -> None:
        """The metered days, and what they would have cost with the house at its day temperature all the time
        (savings.py), with the heat loss coefficient, the prices and the tariff in use now."""
        options, learner = self.options, self.learner
        price, lag = heat_price(options), int(options[CONF_METER_LAG])
        self.saving_days = (price, [])
        inputs = SetbackInputs(
            comfort=0.0,
            outdoor=0.0,
            hours=0.0,
            ua=data.ua or 0.0,
            time_constant=data.time_constant or 0.0,
            heat_up_rate=0.0,
            heat_price=price,
            recovery_loss=RECOVERY_LOSS.get(options[CONF_HEAT_SOURCE], 0.0),
            return_penalty=float(options[CONF_RETURN_PENALTY]),
            recovery_return_rise=data.return_rise or 0.0,
            min_room_temperature=0.0,
            tariff=tariff,
            year_kwh=year_kwh,
        )
        missing = "return_tariff" in data.setback_missing
        saved = [] if data.ua is None else saved_days(learner.lowering_days(lag), data.ua, data.time_constant, price, inputs, missing)
        records = {date.fromisoformat(day["date"]): day for day in learner.days}
        outdoor = {day: value for day, record in records.items() if (value := _plain(record.get("outdoor"))) is not None}
        if not (days := metered(learner.metered_days(lag), saved, outdoor)):
            return
        warm = [day.kwh for day in days if day.outdoor is not None and day.outdoor >= HEATING_LIMIT]
        base = max(data.heat_loss.base_kwh_per_day, 0.0) if data.heat_loss else median(warm) if len(warm) >= WARM_DAYS_MIN else None
        # what the thermostats do by themselves says nothing of a day under Degree Dealer's control that was not recorded
        measured = min((day for day, record in records.items() if "lowered" in record and not record.get("estimated")), default=None)
        usual_rooms, shown = self._usual_rooms(data.time_constant), []
        for item in days:
            record, usual = records.get(item.day, {}), None
            # a day of part samples, or one watched by a version that did not know the lowering, stays unknown
            unwatched = not record.get("samples") or record.get("source") == "statistics"
            if usual_rooms is not None and item.outdoor is not None and item.outdoor < HEATING_LIMIT and (measured is None or item.day < measured) and unwatched:
                usual = self._usual_day(item.day, item.outdoor, usual_rooms)
            setpoint, drop = _plain(record.get("setpoint_mean")), _plain(record.get("setpoint_drop"))
            guessed = setpoint is None
            if setpoint is not None:
                drop = drop or 0.0
            elif usual is not None:
                # the hourly temperatures may show that the rooms were not lowered that night
                kept = record.get("lowered") == 0
                setpoint, drop = (usual["setpoint_day"], 0.0) if kept else (usual["setpoint_mean"], usual["setpoint_drop"])
            lowering = record if "lowered" in record else usual
            if (
                item.saved_kwh is None
                and lowering is not None
                and item.outdoor is not None
                and item.outdoor < HEATING_LIMIT
                and (record.get("heater") or 0.0) <= HEATER_SHARE_MAX
                and ("lowered" not in record or whole_day(record))
            ):
                indoor = _plain(record.get("indoor"))
                if indoor is None and usual is not None:
                    indoor = usual["setpoint_mean"]
                if indoor is not None:
                    item = rough_day(item.day, item.kwh, item.outdoor, indoor, lowering, data.ua, base, data.time_constant, price, inputs, missing) or item
            shown.append(replace(item, setpoint_mean=setpoint, setpoint_drop=drop, setpoint_assumed=guessed and setpoint is not None))
        self.saving_days = (price, shown)
        data.savings = summary(shown, price, now.date())

    def _usual_rooms(self, time_constant: float | None) -> tuple[dict[str, float], dict[str, Any], dict[str, float]] | None:
        """How the rooms cool, and the setbacks and evening setpoints their thermostats had by themselves."""
        learner = self.learner
        # without the levels (learnt by an earlier version): the day temperature of the rooms that are lowered
        levels = {area: median(night[2] for night in usual.values()) for area, usual in learner.own_setbacks.items() if usual} | learner.own_levels
        if not levels:
            return None
        rooms = [room for room in self.options[CONF_ROOMS] if room.get(ROOM_CLIMATES) or room.get(ROOM_TEMPERATURES)]
        house = time_constant or SLOW_TIME_CONSTANT
        constants = {room[ROOM_AREA]: float(round(learner.room(room[ROOM_AREA]).time_constant or house)) for room in rooms}
        # when an extra heat source ran is not known
        setbacks = {room[ROOM_AREA]: learner.own_setbacks.get(room[ROOM_AREA]) or {} for room in rooms if not room.get(ROOM_HEATER)}
        known = (constants, setbacks, levels)
        if self._usual_known != known:
            self._usual_known, self._usual_days = known, {}
        return known

    def _usual_day(self, day: date, outdoor: float, usual: tuple[dict[str, float], dict[str, Any], dict[str, float]]) -> dict[str, float] | None:
        """The day with the setback the thermostats had by themselves (earlier.assumed_day), worked out once."""
        constants, setbacks, levels = usual
        key = (day, round(outdoor, 1))
        if key not in self._usual_days:
            self._usual_days[key] = assumed_day(day, outdoor, list(constants), setbacks, levels, constants)
        return self._usual_days[key]

    def _year_costs(self, data: DegreeDealerData, now: datetime) -> None:
        """The year's cost so far, its projection to the year's end and the aconto settlement.

        Money is rounded to 2 decimals, the projected kWh to whole kWh. The tariff's charge is
        taken only from the tariff in use (data.tariff: a stale one gives None), so a missing
        tariff never makes the year look cheaper. The projection needs the year's heat so far,
        the heat loss fit in use and last year's weather for the days left (see _rest_of_year).
        """
        options = self.options
        price = heat_price(options)
        # only district heating has a return tariff that can be missing
        tariff_known = data.tariff is not None or options[CONF_HEAT_SOURCE] != SOURCE_DISTRICT
        tariff, year_kwh = data.tariff, data.year_kwh
        if year_kwh is not None:
            data.year_heat_cost = round(year_kwh * price, 2)
        if tariff is not None and year_kwh is not None:
            data.year_tariff_cost = round(tariff_charge(tariff, year_kwh), 2)
        fit, sun_source = self._projection_fit(data)
        projected = None
        if fit is not None and year_kwh is not None:
            start = date.fromisoformat(data.year_kwh_until) + timedelta(days=1) if data.year_kwh_until else date(now.year, 1, 1)
            projected = project_year_kwh(year_kwh, self._rest_of_year(now, sun_source, start), fit)
        if projected is not None:
            data.year_projected_kwh = round(projected)
        projected_cost = None
        if projected is not None and tariff_known:
            fixed = float(options[CONF_FIXED_CHARGES_PER_YEAR])
            projected_cost = projected * price + (tariff_charge(tariff, projected) if tariff is not None else 0.0) + fixed
            data.year_projected_cost = round(projected_cost, 2)
        aconto = float(options[CONF_ACONTO_PER_MONTH])
        if aconto > 0:
            # the months of the calendar year begun so far, in local time (now)
            data.aconto_paid = round(aconto * now.month, 2)
            data.aconto_year = round(12 * aconto, 2)
            # the aconto covers the fixed charges too: without them the settlement would look too good
            if projected_cost is not None and float(options[CONF_FIXED_CHARGES_PER_YEAR]) > 0:
                data.settlement = round(data.aconto_year - projected_cost, 2)

    def _projection_fit(self, data: DegreeDealerData) -> tuple[HeatLossFit | None, str | None]:
        """The heat loss fit the year is projected with, and the sun's source for a fit with the sun.

        The coefficient in use: the learnt one, the learnt one with the sun, or the manual one with
        the learnt base load. None without a fit (the base load is needed too).
        """
        if data.ua_source == "manual":
            if data.heat_loss is None or data.ua is None:
                return None, None
            manual = HeatLossFit(
                ua=data.ua, base_kwh_per_day=data.heat_loss.base_kwh_per_day, days=data.heat_loss.days, r2=data.heat_loss.r2
            )
            return manual, None
        if data.ua_source == "learnt_sun" and data.heat_loss_sun is not None:
            return data.heat_loss_sun, _sun_source(self.options)
        if data.ua_source == "learnt" and data.heat_loss is not None:
            return data.heat_loss, None
        return None, None

    def _rest_of_year(
        self, now: datetime, sun_source: str | None, start: date | None = None
    ) -> list[tuple[float | None, float | None, float | None]]:
        """The days of the calendar year from start (default: after today; the day after the newest
        meter day, so the meter's lag and today are predicted too) to its end, each as last year's (outdoor mean, indoor mean,
        sun in kWh/m²) of the same date (a 29 February is 28 February last year). A value the learnt
        days do not have is None; the sun only from the same source as the fit's (sun_source)."""
        by_date = {day["date"]: day for day in self.learner.days}
        day = start or now.date() + timedelta(days=1)
        rows: list[tuple[float | None, float | None, float | None]] = []
        while day.year == now.year:
            last = _same_day_last_year(day)
            record = by_date.get(last.isoformat(), {})
            # the day's sun as heat_loss_sun_days reads it: kWh/m², of the source the fit uses only
            sun = _plain(record.get("sun"))
            same_source = sun_source is not None and record.get("sun_source") == sun_source
            sun_kwh = sun * 24 / 1000 if same_source and sun is not None and sun >= 0 else None
            rows.append((_plain(record.get("outdoor")), _plain(record.get("indoor")), sun_kwh))
            day += timedelta(days=1)
        return rows

    def _mould_limit(
        self, data: DegreeDealerData, humid: list[HumidRoom], factor: float, now: datetime, ahead: bool = False
    ) -> None:
        """The lowest room temperature of the setback: the configured one, raised where mould would grow.

        Each heated room with a humidity reading (an unheated one is not set back) is kept warm
        enough in the coming night for its coldest surface to stay below the limits
        (mould.night_min_temperature), at the night's forecast outdoor temperature, else at the
        colder of the evening's and the day's mean less EVENING_MARGIN. The setback is the same for
        every room, so the room with the least to spare sets it: its own setpoint minus its limit
        is the setback it allows, in house terms comfort minus that (a thermostat that does not
        answer counts as at comfort). During the night the setpoints are the night's: the values
        of the fixed plan are kept. Without the night's outdoor temperature the corners are not
        known: no setback below comfort. Not rounded here: the cap is rounded down once.
        """
        configured = float(self.options[CONF_MIN_ROOM_TEMP])
        data.min_room_temperature = configured
        if data.window is None:
            return
        window_start, window_end = data.window
        hours = (window_end.astimezone(dt_util.UTC) - window_start.astimezone(dt_util.UTC)).total_seconds() / 3600
        if self._heat_after():
            # the rooms stay cool while they heat up after the night: as long as the deepest setback allowed needs
            hours += min(
                heat_up_hours(float(self.options[CONF_MAX_SETBACK]), data.heat_up_rate or DEFAULT_HEAT_UP_RATE, data.dead_time) or 0.0,
                HEAT_AFTER_MAX_HOURS,
            )
        limits: list[tuple[float, float, str, str]] = []
        evening_away = self._evening_comfort(window_start) is not None
        for room in humid:
            outdoor = data.night_outdoor
            if outdoor is None:
                continue
            if data.night_outdoor_source != "forecast":
                # the evening is warmer than the night: no forecast must not allow a deeper night
                outdoor = min(outdoor, room.day_outdoor if room.day_outdoor is not None else outdoor) - EVENING_MARGIN
            limit = night_min_temperature(room.vapour, room.day_temperature, outdoor, hours, factor)
            if not ahead:
                room.status.mould_min_temperature = round(limit, 1)  # the coming night's, on the Rooms page
            setpoint = room.setpoint if room.setpoint is not None else data.comfort
            if evening_away or self.control.room_is_away(room.status.area_id):
                setpoint = self.control.room(room.status.area_id).comfort or setpoint
            # from the comfort depth_cap rounds to 0.01 K: the rounding must not give a room more to spare
            house = limit if data.comfort is None or setpoint is None else round(data.comfort, 2) - (setpoint - limit)
            limits.append((house, limit, room.status.name, room.status.area_id))
        plan = self.learner.night_plan
        if now >= window_start and plan is not None and plan.get("start") == window_start.isoformat() and "mould" in plan:
            # the night's setpoints are not the day's: the values the plan was fixed with
            kept = plan["mould"]
            data.min_room_temperature = max(configured, float(kept["min_room_temperature"]))
            data.mould_min_temperature, data.mould_min_area = kept["mould_min_temperature"], kept["mould_min_area"]
            data.mould_min_room = next((status.name for status in data.rooms if status.area_id == data.mould_min_area), None)
            data.mould_raised, data.mould_no_outdoor = bool(kept["mould_raised"]), bool(kept["mould_no_outdoor"])
            return
        if data.night_outdoor is None and humid:
            if data.comfort is not None and data.comfort > configured:
                data.min_room_temperature, data.mould_raised, data.mould_no_outdoor = data.comfort, True, True
            return
        if limits:
            house, limit, name, area_id = max(limits)
            data.mould_min_temperature, data.mould_min_room, data.mould_min_area = round(limit, 1), name, area_id
            data.min_room_temperature = max(configured, house)
            data.mould_raised = house > configured

    def _night_comfort(self, window: tuple[datetime, datetime], now: datetime, day_values: list[float | None]) -> float | None:
        """The temperature the coming night sets back from: the one its plan was fixed with, once it
        is fixed; before, the mean day setpoint now (what the owner's automation lowers, `day -
        setback`; RoomLearner.day_value); in a night without a plan's, the one before it
        (HouseLearner.night_comfort). The learnt comfort only without any: it lags the setpoints by
        hours (an evening raised at 20:00 still read the afternoon's)."""
        learner = self.learner
        window_start = window[0]
        plan = learner.night_plan
        if plan is not None and plan.get("start") == window_start.isoformat() and isinstance(plan.get("comfort"), int | float):
            return float(plan["comfort"])
        if now >= window_start:
            return learner.night_comfort(window_start)
        if (planned := self._evening_comfort(window_start)) is not None:
            return planned
        if (current := day_setpoint(day_values)) is not None:
            return current
        return learner.comfort

    def _evening_comfort(self, start: datetime) -> float | None:
        """What a night after an away period sets back from: the rooms' day temperatures (controller.async_update),
        not the away temperature their thermostats have then. None in any other evening or without the control."""
        if not self.control.enabled or not controlled_rooms(self.options):
            return None
        if not level_at(house_plan(self.options), start - timedelta(minutes=1), self.control.special_days()).away:
            return None
        controlled = {room[ROOM_AREA] for room in controlled_rooms(self.options)}
        areas = [room[ROOM_AREA] for room in self.options[CONF_ROOMS]]
        return day_setpoint([self.control.room(area).comfort if area in controlled else self.learner.room(area).day_setpoint for area in areas])

    def _cold_snap(self, data: DegreeDealerData, now: datetime) -> None:
        """Whether a cold spell holds the night's setback and the away periods back (cold.py).

        The fresh hourly forecast's next 24 hours, else the outdoor temperature now; a stale forecast
        is not used. Off: nothing is held back, whatever the weather. Not known: not on.
        """
        options = self.options
        if not options[CONF_COLD_SNAP]:
            self._cold_on = False
            data.cold_setback = None
            return
        forecast = None
        if self._forecast_at is not None and now - self._forecast_at <= FORECAST_MAX_AGE:
            forecast = coldest_forecast(self._forecast, now)
        self._cold_on = cold_spell(self._cold_on, float(options[CONF_COLD_SNAP_TEMPERATURE]), (forecast, data.outdoor))
        data.cold_setback = float(options[CONF_COLD_SNAP_SETBACK]) if self._cold_on else None

    def _wished_depth(self, start: datetime) -> float | None:
        """How far the weekly plan lowers the coming night; None while the thermostats are the owner's own to set."""
        if not self.control.enabled or not controlled_rooms(self.options):
            return None
        house = house_plan(self.options)
        special = self.control.special_days()
        evening = level_at(house, start - timedelta(minutes=1), special)
        return max(round(evening.day - night_base(house, start, special), 2), 0.0)

    def _heat_after(self) -> bool:
        """While Degree Dealer controls the thermostats without preheat the night's heating starts when the night ends
        (its setback lasts until the rooms are warm again); with preheat, or for the owner's own automation, the rooms
        are warm again by then."""
        return self.control.enabled and not self.options[CONF_PREHEAT]

    def _morning(self, window_end: datetime) -> tuple[float, float]:
        """For a night heated up after its end: (hours after the end until the weekly plan gives something else, at
        most HEAT_AFTER_MAX_HOURS: the setback ends then; hours after the end until the sun is up, at most those: the
        saving counts only until then, as the sun and the day's own heat would lower the heating anyway)."""
        change = next_change(house_plan(self.options), window_end, self.control.special_days())
        until = HEAT_AFTER_MAX_HOURS
        if change is not None:
            until = min(until, max((change.at - window_end.astimezone(dt_util.UTC)).total_seconds() / 3600, 0.0))
        latitude, longitude = self.hass.config.latitude, self.hass.config.longitude
        if latitude is None or longitude is None:
            return until, 0.0  # not known when the sun is up: no saving after the night
        # stepped in real time (UTC)
        end, dark = window_end.astimezone(dt_util.UTC), 0.0
        while dark < until and sun_elevation(end + timedelta(hours=dark), latitude, longitude) <= 0.0:
            dark += 1 / 6
        return until, min(dark, until)

    def _away_morning(self, end: datetime) -> bool:
        return level_at(house_plan(self.options), end, self.control.special_days()).away

    def _night_inputs(
        self,
        data: DegreeDealerData,
        window: tuple[datetime, datetime],
        now: datetime,
        day_values: list[float | None],
        heat_up: Any,
        rated: list[dict[str, Any]],
        humid: list[HumidRoom],
        factor: float,
        ahead: bool = False,
        comfort: float | None = None,
    ) -> None:
        """What a night is worked out with: its window, comfort and outdoor temperature, the heat-up rate at it, the
        mould limit and what is missing. ahead: a later night (_later_nights), on a copy of the data: only a forecast
        gives its outdoor temperature (the one now is not that night's), and the rooms' own status is not touched.
        comfort: the night's own, when it is known (_later_nights), else _night_comfort."""
        data.window = window
        data.night_outdoor, data.night_outdoor_source = None, None
        data.comfort = comfort if comfort is not None else self._night_comfort(window, now, day_values)
        forecast = self.night_forecast(*window, now, data.outdoor)
        if forecast is not None:
            data.night_outdoor, data.night_outdoor_source = round(forecast, 1), "forecast"
        elif data.outdoor is not None and not ahead:
            data.night_outdoor, data.night_outdoor_source = data.outdoor, "current"
        if heat_up is not None:
            # the learnt heat-up at the night's outdoor temperature, after the learnt dead time
            # only a forecast may make it faster: the evening's temperature is warmer than the night's
            tonight = heat_up_rate_at(
                heat_up, rated, now, data.night_outdoor, data.time_constant, data.night_outdoor_source == "forecast"
            )
            data.heat_up_rate, data.dead_time = tonight.rate, heat_up.dead_time
            data.heat_up_base, data.heat_up_outdoor = heat_up.rate, heat_up.outdoor
            data.heat_up_slope, data.heat_up_slope_source = tonight.slope, tonight.source
            data.heat_up_limit = tonight.limit
        self._mould_limit(data, humid, factor, now, ahead=ahead)
        data.setback_missing = [
            key
            for key, value in (
                ("heat_loss_coefficient", data.ua),
                ("time_constant", data.time_constant),
                ("comfort_temperature", data.comfort),
                ("outdoor_temperature", data.night_outdoor),
            )
            if value is None
        ]

    def _night_economics(self, data: DegreeDealerData, tariff: Any, year_kwh: float | None, return_penalty: float, fast_drop_ratio: float | None) -> None:
        """The setback options of the night data was given (_night_inputs), with the model of cooling in use."""
        options = self.options
        ua, time_constant, comfort, outdoor = data.ua, data.time_constant, data.comfort, data.night_outdoor
        if not data.setback_missing and None not in (ua, time_constant, comfort, outdoor):
            # real time: a night with a clock change is an hour shorter or longer
            hours = (data.window[1].astimezone(dt_util.UTC) - data.window[0].astimezone(dt_util.UTC)).total_seconds() / 3600
            heat_after = self._heat_after()
            until, dark = self._morning(data.window[1]) if heat_after else (None, None)
            inputs = (
                SetbackInputs(
                    comfort=data.comfort,
                    outdoor=data.night_outdoor,
                    hours=hours,
                    ua=data.ua,
                    time_constant=data.time_constant,
                    heat_up_rate=data.heat_up_rate,
                    dead_time=data.dead_time,
                    heat_price=heat_price(options),
                    recovery_loss=RECOVERY_LOSS.get(options[CONF_HEAT_SOURCE], 0.0),
                    return_penalty=return_penalty,
                    recovery_return_rise=data.return_rise,
                    min_room_temperature=data.min_room_temperature,
                    tariff=tariff,
                    year_kwh=year_kwh,
                    heat_after=heat_after,
                    heat_after_until=until,
                    saving_after=dark,
                )
            )
            two_stage = (
                replace(
                    inputs,
                    # the fast drop scales with how far the house is above outdoor tonight
                    fast_drop=fast_drop_ratio * max(comfort - outdoor, 0.0),  # type: ignore[operator]
                    fast_time_constant=data.fast_time_constant,
                    slow_time_constant=data.slow_time_constant,
                )
                if data.two_stage_learnt
                else None
            )
            used, shadow = (two_stage, inputs) if data.cooling_model == "two_stage" else (inputs, two_stage)
            data.setback_inputs = used
            max_setback, min_saving = float(options[CONF_MAX_SETBACK]), float(options[CONF_MIN_SAVING])
            data.setback, data.setback_options = plan_setback(used, max_setback, min_saving)  # type: ignore[arg-type]
            if shadow is not None:
                data.setback_shadow = plan_setback(shadow, max_setback, min_saving)[1]

    def _night_caps(self, data: DegreeDealerData, nights: list[dict[str, Any]] | None = None) -> None:
        """The model's best depth and the deepest setback allowed for the night data has (_night_inputs). nights: the
        records to go by (the learner's, or those with the test nights planned before a later night, _later_nights)."""
        options = self.options
        learner = self.learner
        nights = learner.nights if nights is None else nights
        data.exploring = learner.exploring
        data.last_night = learner.nights[-1] if learner.nights else None
        data.test_counts = depth_counts(nights)
        if not data.setback_missing:
            data.model_best = data.setback.depth if data.setback else 0.0
        if data.comfort is not None:
            data.depth_cap = comfort_cap(
                nights,
                depth_cap(data.comfort, data.min_room_temperature, float(options[CONF_MAX_SETBACK])),
            )
            if not data.heat_up_rate_learnt:
                # the start time (or, heated up after the night, how long the morning is cool) rests on a guessed
                # heat-up rate: no deeper than the shallowest test, for a test night and the model's pick alike
                data.depth_cap = min(data.depth_cap, TEST_DEPTHS[0])

    def _night_choice(self, data: DegreeDealerData, now: datetime, nights: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
        """The plan the night data has would get if it were fixed now (no stored state changes): a test depth, the
        weekly plan's night temperature or the most profitable depth, within the caps (_night_caps; nights as there)."""
        options = self.options
        learner = self.learner
        nights = learner.nights if nights is None else nights
        assert data.window is not None
        window_start, window_end = data.window
        after = self._heat_after()
        choice = None
        wished = self._wished_depth(window_start)
        fixed = wished is not None and options[CONF_NIGHT_MODE] == NIGHT_PLAN
        # a cold spell (cold.py) is one more cap: named in the plan when it is the lowest of the caps
        cold = data.cold_setback
        cap_reason = None
        if cold is not None:
            others = [value for value in (data.depth_cap, wished) if value is not None]
            cap_reason = "cold_snap" if others and cold < min(others) - 1e-9 else None
            if wished is not None:
                wished = min(wished, cold)  # the owner's night temperature, held back in the cold spell
        if data.depth_cap is not None or fixed:
            cap = data.depth_cap or 0.0
            if wished is not None:
                cap = min(cap, wished)  # never below the weekly plan's night temperature
            if cold is not None:
                cap = min(cap, cold)
            mode, depth = None, None
            # a test depth must leave time to cool before heating starts; one that does not is
            # skipped (it would never get a valid night) and the model picks instead
            rate = data.heat_up_rate or DEFAULT_HEAT_UP_RATE
            test_cap = min(cap, recoverable_depth(window_start, window_end, rate, data.dead_time, after))
            # the first depth that loses money, once the return rise it is charged with is measured: no test from there on
            losing = min((option.depth for option in data.setback_options if option.net < 0), default=None) if data.return_rise_learnt else None
            # a test night is a setback below comfort: only with the night's outdoor temperature (AGENTS.md)
            if learner.exploring and data.night_outdoor is not None and (test := choose_test_depth(nights, test_cap, losing)) is not None:
                mode, depth = "test", test
            elif fixed and wished is not None:
                # the owner's own night temperature, whatever it saves, but not deeper than the house can be
                # heated up from, or than is safe: a guessed heat-up rate, cold mornings, an unknown mould limit
                possible = min(recoverable_depth(window_start, window_end, rate, data.dead_time, after), comfort_cap(nights, wished))
                if not data.heat_up_rate_learnt:
                    possible = min(possible, TEST_DEPTHS[0])
                if data.night_outdoor is None:
                    possible = 0.0
                mode, depth = NIGHT_PLAN, wished if possible >= wished else max(math.floor(possible * 10) / 10, 0.0)
            elif not data.setback_missing:
                # the best depth within the cap that still saves the minimum (its own net, not the
                # model's best cut down)
                allowed = [
                    option
                    for option in data.setback_options
                    if option.depth <= cap + 1e-9 and option.net >= float(options[CONF_MIN_SAVING])
                ]
                mode, depth = "advice", max(allowed, key=lambda option: option.net).depth if allowed else 0.0
            if mode is not None and depth is not None:
                recovery = recovery_start(window_start, window_end, depth, rate, data.dead_time, after)
                if recovery is None:
                    # cannot be recovered within the night (or, after it, within HEAT_AFTER_MAX_HOURS)
                    mode, depth = NIGHT_PLAN if mode == NIGHT_PLAN else "advice", 0.0
                warm = warm_at(window_end, depth, rate, data.dead_time, after)
                # the weekly plan gives something else (an away period) before the house is warm again: the heat-up ends
                # then, and the morning is not judged (nor is its heat-up measured beyond it)
                cut = False
                if after and warm > window_end:
                    change = next_change(house_plan(options), window_end, self.control.special_days())
                    if change is not None and change.at < warm.astimezone(dt_util.UTC):
                        warm, cut = change.at.astimezone(window_end.tzinfo), True
                # what the model says this depth does, checked against the night afterwards
                predicted = None
                option = next((option for option in data.setback_options if abs(option.depth - depth) < 1e-6), None)
                if depth and option is not None and data.comfort is not None and data.ua is not None:
                    predicted = night_prediction(
                        option,
                        data.comfort,
                        data.ua,
                        rate,
                        float(options[CONF_SETPOINT_MARGIN]),
                        data.heat_up_rate_learnt,
                        data.dead_time,
                        data.cooling_model,
                        {
                            data.cooling_model: option,
                            ("single" if data.cooling_model == "two_stage" else "two_stage"): next(
                                (other for other in data.setback_shadow if abs(other.depth - depth) < 1e-6), None
                            ),
                        },
                    )
                choice = {
                    "start": window_start.isoformat(),
                    "end": window_end.isoformat(),
                    "depth": depth,
                    "mode": mode,
                    "recovery_start": recovery.isoformat() if recovery else None,
                    # without preheat heating starts when the night ends: warm again a room that cooled the whole
                    # depth needs after it; with preheat at the night's end
                    "heat_after": after,
                    "warm_at": warm.isoformat(),
                    "heat_cut": cut,
                    "model_best": data.model_best,
                    # the cap that held the depth back, when it is a cold spell (cold.py), and the cold spell's deepest setback
                    "cap_reason": cap_reason,
                    "cold_setback": cold,
                    # the comfort is judged by it: not of a morning that begins with an away period
                    "rate_learnt": data.heat_up_rate_learnt and not cut and not (wished is not None and self._away_morning(window_end)),
                    # the heat-up the recovery start rests on
                    "heat_up_rate": rate,
                    "dead_time": data.dead_time,
                    # what the night was worked out with (the forecast or the current value)
                    "outdoor": data.night_outdoor,
                    "outdoor_source": data.night_outdoor_source,
                    # the day setpoint the night sets back from, kept through the night
                    "comfort": data.comfort,
                    "predicted": predicted,
                    "lowest_room_temperature": float(options[CONF_MIN_ROOM_TEMP]),
                    # the room temperature the depth is predicted to follow (sensor plan_curve)
                    "curve": _night_curve(data.setback_inputs, data.window, depth),
                    # the mould limit the night was fixed with, kept through the night
                    "mould": {
                        "min_room_temperature": data.min_room_temperature,
                        "mould_min_temperature": data.mould_min_temperature,
                        "mould_min_area": data.mould_min_area,
                        "mould_raised": data.mould_raised,
                        "mould_no_outdoor": data.mould_no_outdoor,
                    },
                }
        return choice

    def _later_nights(
        self, data: DegreeDealerData, now: datetime, night_args: tuple[Any, ...], economics_args: tuple[Any, ...]
    ) -> list[dict[str, Any]]:
        """The nights after the coming one within the outlook (outlook.HOURS), planned as the coming night would be if it
        were fixed now: with that night's forecast, comfort, weekly plan, mould limit and heat-up rate, on a copy of the
        data (nothing stored changes). Only a preview for the plan shown: each night is fixed in the hour before it. A
        night the forecast does not cover has no plan; the cold spell and the summer stop as they are now.

        With the control on a night sets back from that evening's day temperature in the weekly plan: the coming night's
        comfort moved by how much it differs from the coming evening's (the rooms keep their offsets). A test night
        planned before counts as one more night at its depth, not judged (it has not happened yet), so the later nights
        go up step by step as the tests would."""
        if data.window is None:
            return []
        # real time, as outlook.py: a clock change must not move the end by an hour
        last = now.astimezone(dt_util.UTC) + timedelta(hours=OUTLOOK_HOURS)
        later: list[dict[str, Any]] = []
        house, special = house_plan(self.options), self.control.special_days()
        evening = level_at(house, data.window[0] - timedelta(minutes=1), special).day
        nights = list(self.learner.nights)
        # a test night that has ended but is still watched (learner.night) is not in the records yet; its depth is known
        # while it heats up after its end (heat_after_plan; with preheat the watch after the end is short)
        running = self.learner.night
        if running and running.get("plan") == "test" and all(night.get("start") != running.get("start") for night in nights):
            ended = next(
                (plan for plan in (self.learner.heat_after_plan, self.learner.night_plan) if plan and plan.get("start") == running.get("start")),
                None,
            )
            if ended and ended.get("depth"):
                nights.append({"start": ended["start"], "end": ended["end"], "depth": ended["depth"], "valid": True, "comfort_reached": None})
        coming = data.night_plan or data.night_preview
        if coming and coming.get("mode") == "test" and all(night.get("start") != coming["start"] for night in nights):
            nights.append({"start": coming["start"], "end": coming["end"], "depth": coming["depth"], "valid": True, "comfort_reached": None})
        window = next_window(data.window[1], *night_times(self.options))
        while window[0].astimezone(dt_util.UTC) < last:
            ahead = replace(
                data,
                setback=None,
                setback_options=[],
                setback_shadow=[],
                setback_inputs=None,
                model_best=None,
                depth_cap=None,
                mould_min_temperature=None,
                mould_min_room=None,
                mould_min_area=None,
                mould_raised=False,
                mould_no_outdoor=False,
            )
            comfort = None
            # only rooms Degree Dealer controls follow the weekly plan (as _wished_depth and _evening_comfort)
            if self.control.enabled and controlled_rooms(self.options) and data.comfort is not None:
                comfort = data.comfort + level_at(house, window[0] - timedelta(minutes=1), special).day - evening
            self._night_inputs(ahead, window, now, *night_args, ahead=True, comfort=comfort)
            if "return_tariff" in data.setback_missing:
                ahead.setback_missing.append("return_tariff")
            if ahead.night_outdoor is not None:
                self._night_economics(ahead, *economics_args)
                self._night_caps(ahead, nights)
                choice = self._night_choice(ahead, now, nights)
                if choice is not None and choice["mode"] == "test":
                    nights.append({"start": choice["start"], "end": choice["end"], "depth": choice["depth"], "valid": True, "comfort_reached": None})
                if choice is not None:
                    later.append(
                        {key: choice[key] for key in ("start", "end", "depth", "mode", "recovery_start", "warm_at", "outdoor", "comfort")}
                    )
            window = next_window(window[1], *night_times(self.options))
        return later

    def _plan_night(self, data: DegreeDealerData, now: datetime) -> None:
        """Fix the depth of the coming night an hour before it starts and keep it until it ends.

        The owner's automation applies it, so it must not move during the night. Trying setbacks
        picks the test depth step by step up (choose_test_depth); otherwise the most profitable depth within
        the cap that saves the minimum. Both stay within the settings and below a depth that kept
        missing comfort.
        """
        options = self.options
        learner = self.learner
        if data.window is None:
            return
        window_start, window_end = data.window
        self._night_caps(data)
        plan = learner.night_plan
        if plan is not None and (plan.get("start"), plan.get("end", window_end.isoformat())) != (window_start.isoformat(), window_end.isoformat()):
            if _heating_after(plan, now):
                learner.heat_after_plan = plan  # the night has ended, its heat-up after it has not
            # an earlier night, or the night's times were changed: a running one keeps its depth
            plan = learner.night_plan = moved_night(plan, window_start, window_end, now)
        # the weekly plan changes before a heat-up after the night is warm again (the night moved, the plan edited):
        # it ends there, for the plan, the ended night's and its record
        for running in (learner.night_plan, learner.heat_after_plan, learner.night):
            if running and running.get("heat_after") and (end := dt_util.parse_datetime(running.get("end") or "")) is not None:
                change = next_change(house_plan(options), end, self.control.special_days())
                cut_heat_up(running, change.at if change is not None else None)
        if learner.heat_after_plan is not None and not _heating_after(learner.heat_after_plan, now):
            learner.heat_after_plan = None
        data.heat_after = learner.heat_after_plan
        data.night_running = now >= window_start
        after = self._heat_after()
        # what the plan would be now: shown before the night, fixed once in time for the automation
        choice = self._night_choice(data, now)
        fixed = self._wished_depth(window_start) is not None and options[CONF_NIGHT_MODE] == NIGHT_PLAN
        if plan is not None and fixed and choice is not None and choice["mode"] != "test" and plan.get("depth") != choice["depth"]:
            # the night temperature was changed: planned anew, but not for a sensor that is gone for a moment. In the
            # night only one that was not lowered because of such a sensor
            unknown = plan.get("mode") == NIGHT_PLAN and plan.get("outdoor") is None
            if data.night_outdoor is not None and (not data.night_running or unknown):
                plan = learner.night_plan = None
        if plan is not None and choice is not None and not data.night_running and bool(plan.get("heat_after")) != after:
            # preheat was switched before the night: when to heat up is planned anew
            plan = learner.night_plan = None
        # a night without a plan by its start gets none: the automation has applied its own by then. The weekly
        # plan's temperature is applied by Degree Dealer itself: also from now on, once it is known outdoors
        deciding = window_start - PLAN_LEAD <= now < window_start or (data.night_running and fixed and data.night_outdoor is not None)
        if plan is None and deciding and choice is not None:
            plan = learner.night_plan = {**choice, "decided_at": now.isoformat()}
        data.night_plan = plan
        data.night_preview = None if plan is not None or data.night_running else choice
