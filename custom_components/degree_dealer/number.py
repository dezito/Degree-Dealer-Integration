"""Each controlled room's offset, the weekly plan's temperatures, and the settings with a value that the dashboard has."""
from __future__ import annotations

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfLength, UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DegreeDealerConfigEntry
from .const import (
    CONF_ACONTO_PER_MONTH,
    CONF_BOOST_MINUTES,
    CONF_BOOST_RAISE,
    CONF_COLD_SNAP_SETBACK,
    CONF_COLD_SNAP_TEMPERATURE,
    CONF_CONTROL_MODE,
    CONF_FIXED_CHARGES_PER_YEAR,
    CONF_BOILER,
    CONF_BOILER_PAUSE,
    CONF_BOILER_RUN,
    CONF_FUEL_PRICE,
    CONF_HEAT_PER_UNIT,
    CONF_HEAT_PRICE,
    CONF_HEAT_SOURCE,
    CONF_HEATER_MARGIN,
    CONF_HEATER_MAX_TEMPERATURE,
    CONF_HEATER_PAUSE,
    CONF_HEATER_RUN,
    CONF_HOLIDAY_TEMPERATURE,
    CONF_HOME_DISTANCE,
    CONF_MANUAL_UA,
    CONF_MAX_SETBACK,
    CONF_METER_LAG,
    CONF_MIN_ROOM_TEMP,
    CONF_MIN_SAVING,
    CONF_OVERRIDE_HOURS,
    CONF_RECOVERY_RETURN_RISE,
    CONF_RETURN_LIMIT_MAX,
    CONF_RETURN_LIMIT_MIN,
    CONF_RETURN_PENALTY,
    CONF_SETPOINT_MARGIN,
    CONF_SUMMER_TEMPERATURE,
    CONF_SUPPLY_MAX,
    CONF_SUPPLY_MIN,
    CONF_SURFACE_FACTOR,
    CONF_TARGET_RETURN,
    LIMIT_MODES,
    SOURCE_SETTINGS,
    heat_per_unit,
    heat_price,
    ROOM_AREA,
    TEMPERATURE_KEYS,
    WEEKDAYS,
)
from .control import TARGET_MAX, TARGET_MIN
from .controller import OFFSET_MAX, controlled_rooms, has_thermostats
from .entity import DegreeDealerRoomEntity, DegreeDealerSettingEntity
from .heater_control import heater_rooms
from .weekly import house_plan

PARALLEL_UPDATES = 0

_TEMPERATURE = (UnitOfTemperature.CELSIUS, NumberDeviceClass.TEMPERATURE)
_DIFFERENCE = (UnitOfTemperature.KELVIN, NumberDeviceClass.TEMPERATURE_DELTA)
# the settings with a value: lowest, highest and step (as in config_flow.py for those it has too), the unit ($: the currency)
SETTINGS = (
    (CONF_HOLIDAY_TEMPERATURE, (5, 25, 0.5), *_TEMPERATURE),
    (CONF_SUMMER_TEMPERATURE, (10, 25, 0.5), *_TEMPERATURE),
    (CONF_OVERRIDE_HOURS, (0.5, 12, 0.5), UnitOfTime.HOURS, None),
    (CONF_BOOST_RAISE, (0.5, 5, 0.5), *_DIFFERENCE),
    (CONF_BOOST_MINUTES, (15, 240, 15), UnitOfTime.MINUTES, None),
    (CONF_HOME_DISTANCE, (1, 200, 1), UnitOfLength.KILOMETERS, NumberDeviceClass.DISTANCE),
    (CONF_HEATER_MARGIN, (0, 50, 1), PERCENTAGE, None),
    (CONF_HEATER_RUN, (0, 720, 15), UnitOfTime.MINUTES, None),
    (CONF_HEATER_PAUSE, (0, 720, 15), UnitOfTime.MINUTES, None),
    (CONF_HEATER_MAX_TEMPERATURE, (15, 28, 0.5), *_TEMPERATURE),
    (CONF_BOILER_RUN, (0, 120, 5), UnitOfTime.MINUTES, None),
    (CONF_BOILER_PAUSE, (0, 120, 5), UnitOfTime.MINUTES, None),
    (CONF_MIN_SAVING, (0, 1000, 0.1), "$", None),
    (CONF_MAX_SETBACK, (0.5, 10, 0.5), *_DIFFERENCE),
    (CONF_COLD_SNAP_TEMPERATURE, (-30, 5, 0.5), *_TEMPERATURE),
    (CONF_COLD_SNAP_SETBACK, (0, 5, 0.5), *_DIFFERENCE),
    (CONF_MIN_ROOM_TEMP, (5, 25, 0.5), *_TEMPERATURE),
    (CONF_SETPOINT_MARGIN, (0.1, 1.0, 0.1), *_DIFFERENCE),
    (CONF_SURFACE_FACTOR, (0.5, 0.95, 0.05), None, None),
    (CONF_RECOVERY_RETURN_RISE, (0, 30, 0.5), *_DIFFERENCE),
    (CONF_HEAT_PRICE, (0, 100, 0.01), "$/kWh", None),
    (CONF_FUEL_PRICE, (0, 1000, 0.01), "$", None),
    (CONF_HEAT_PER_UNIT, (0.1, 50, 0.1), "kWh", None),
    (CONF_RETURN_PENALTY, (0, 1000, 0.1), "$/K/MWh", None),
    (CONF_ACONTO_PER_MONTH, (0, 100000, 1), "$", None),
    (CONF_FIXED_CHARGES_PER_YEAR, (0, 1000000, 1), "$", None),
    (CONF_MANUAL_UA, (0, 5000, 1), "W/K", None),
    (CONF_TARGET_RETURN, (10, 80, 0.5), *_TEMPERATURE),
    (CONF_METER_LAG, (0, 7, 1), "d", None),
    (CONF_RETURN_LIMIT_MIN, (10, 80, 1), *_TEMPERATURE),
    (CONF_RETURN_LIMIT_MAX, (15, 90, 1), *_TEMPERATURE),
    (CONF_SUPPLY_MIN, (10, 90, 1), *_TEMPERATURE),
    (CONF_SUPPLY_MAX, (20, 130, 1), *_TEMPERATURE),
)
CONTROL_SETTINGS = (
    CONF_HOLIDAY_TEMPERATURE,
    CONF_SUMMER_TEMPERATURE,
    CONF_OVERRIDE_HOURS,
    CONF_BOOST_RAISE,
    CONF_BOOST_MINUTES,
    CONF_HOME_DISTANCE,
)
HEATER_SETTINGS = (CONF_HEATER_MARGIN, CONF_HEATER_RUN, CONF_HEATER_PAUSE, CONF_HEATER_MAX_TEMPERATURE)


async def async_setup_entry(
    hass: HomeAssistant, entry: DegreeDealerConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    mode = coordinator.options[CONF_CONTROL_MODE]
    async_add_entities(
        SettingNumber(coordinator, key, *limits, unit.replace("$", hass.config.currency) if unit else None, device_class)
        for key, limits, unit, device_class in SETTINGS
        if (key not in CONTROL_SETTINGS or has_thermostats(coordinator.options))
        and (key not in (CONF_BOILER_RUN, CONF_BOILER_PAUSE) or coordinator.options.get(CONF_BOILER))
        and (key not in HEATER_SETTINGS or heater_rooms(coordinator.options))
        and (key not in SOURCE_SETTINGS or coordinator.options[CONF_HEAT_SOURCE] in SOURCE_SETTINGS[key])
        and (key not in LIMIT_MODES or LIMIT_MODES[key] == mode)
    )
    async_add_entities(PlanTemperature(coordinator, key, TARGET_MIN, TARGET_MAX, 0.5, *_TEMPERATURE) for key in TEMPERATURE_KEYS)
    async_add_entities(RoomOffset(coordinator, room[ROOM_AREA]) for room in controlled_rooms(coordinator.options))


class RoomOffset(DegreeDealerRoomEntity, NumberEntity):
    """How much warmer than the weekly plan's temperatures the room is kept."""

    _attr_device_class = NumberDeviceClass.TEMPERATURE_DELTA
    _attr_native_unit_of_measurement = UnitOfTemperature.KELVIN
    _attr_native_min_value = -OFFSET_MAX
    _attr_native_max_value = OFFSET_MAX
    _attr_native_step = 0.5
    _attr_mode = NumberMode.BOX
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, area_id: str) -> None:  # type: ignore[no-untyped-def]
        super().__init__(coordinator, area_id, "offset")

    @property
    def native_value(self) -> float | None:
        return self.room.offset

    async def async_set_native_value(self, value: float) -> None:
        await self.controller.async_set_offset(self.area_id, value)


class SettingNumber(DegreeDealerSettingEntity, NumberEntity):
    """A setting of the night setback or the control, with the limits it has under Configure."""

    _attr_mode = NumberMode.BOX

    def __init__(  # type: ignore[no-untyped-def]
        self, coordinator, key: str, low: float, high: float, step: float, unit: str | None, device_class: NumberDeviceClass | None
    ) -> None:
        super().__init__(coordinator, key)
        self._attr_native_min_value, self._attr_native_max_value, self._attr_native_step = low, high, step
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class

    @property
    def native_value(self) -> float:
        key, options = self._attr_translation_key, self.coordinator.options
        if self.setting is None:  # not chosen yet: what is used meanwhile
            return round(heat_per_unit(options) if key == CONF_HEAT_PER_UNIT else heat_price(options) * heat_per_unit(options), 2)
        return float(self.setting)

    async def async_set_native_value(self, value: float) -> None:
        await self._async_set_setting(int(value) if self._attr_translation_key == CONF_METER_LAG else value)


class PlanTemperature(SettingNumber):
    """A weekday's day, night or away temperature of the weekly plan."""

    @property
    def native_value(self) -> float:
        kind, _, day = self._attr_translation_key.rpartition("_")  # day_temperature_monday
        plan = house_plan(self.coordinator.options)
        values = {"day_temperature": plan.day, "night_temperature": plan.night, "away_temperature": plan.away}
        return values[kind][WEEKDAYS.index(day)]
