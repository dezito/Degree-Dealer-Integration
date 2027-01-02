"""Reads the heating entities, the meter's statistic and the forecast (snapshot), and feeds the learning (learn)."""
from __future__ import annotations

from collections.abc import Callable
import asyncio
from datetime import date, datetime, timedelta
import logging
import math
from statistics import median
from typing import Any

from homeassistant.components.weather.const import (
    ATTR_FORECAST_TEMP,
    ATTR_FORECAST_TIME,
    DOMAIN as WEATHER_DOMAIN,
    WeatherEntityFeature,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_SUPPORTED_FEATURES,
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar, entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from ..const import (
    CONF_HEAT_ENERGY,
    CONF_OUTDOOR,
    CONF_RECOVERY_MODE,
    CONF_RETURN,
    CONF_ROOMS,
    CONF_SETPOINT_MARGIN,
    CONF_SUPPLY,
    CONF_SUN,
    CONF_WEATHER,
    DOMAIN,
    FORECAST_MAX_AGE,
    FORECAST_REFRESH,
    ROOM_AREA,
    ROOM_CLIMATES,
    ROOM_HEATER,
    ROOM_HUMIDITY,
    ROOM_MOTION,
    ROOM_OPENINGS,
    ROOM_TEMPERATURES,
    night_times,
)
from .. import comfort as comfort_measure
from ..heater_control import heater_running
from ..controller import controlled_rooms, room_unique_id
from ..temperature_units import CELSIUS, temperature_unit
from ..valves import percent, valve_readers
from ..learning import DROP_SETPOINT_MIN, HouseLearner, day_setpoint
from ..openings import OpeningMemory
from ..savings import FROST_MAX, TYPICAL_TIME_CONSTANT, Lowering, house_lowering
from ..solar import (
    SENSOR_STUCK,
    WEATHER_STALE,
    clear_sky_irradiance,
    clear_sky_sum,
    irradiance,
    sensor_sunshine,
    stuck,
    sun_elevation,
)
from ..meters import day_energy_kwh, energy_factor, energy_statistic_id, is_per_day_sensor
from ..model import in_window, night_outdoor, recent_window
from ..nights import NIGHT_TAIL
from .models import RoomReading, Snapshot
from .night_plan import _heats_after

_LOGGER = logging.getLogger(__name__)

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


def _sun_source(options: dict[str, Any]) -> str:
    """Where the sun comes from: a day of one source is never fitted with another's."""
    return f"sensor:{entity_id}" if (entity_id := options.get(CONF_SUN)) else "cloud"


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


class CoordinatorData:
    """Reading the entities and feeding the learning."""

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
        from ..history import async_energy_days  # recorder is only imported when used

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
