"""Each controlled room's day and reduced temperature, and the settings with a value that the dashboard has."""
from __future__ import annotations

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.const import EntityCategory, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DegreeDealerConfigEntry
from .const import (
    CONF_ACONTO_PER_MONTH,
    CONF_AWAY_TEMPERATURE,
    CONF_CONTROL_MODE,
    CONF_FIXED_CHARGES_PER_YEAR,
    CONF_HEAT_PRICE,
    CONF_HOLIDAY_TEMPERATURE,
    CONF_MANUAL_UA,
    CONF_MAX_SETBACK,
    CONF_METER_LAG,
    CONF_MIN_ROOM_TEMP,
    CONF_MIN_SAVING,
    CONF_RECOVERY_RETURN_RISE,
    CONF_RETURN_LIMIT_MAX,
    CONF_RETURN_LIMIT_MIN,
    CONF_RETURN_PENALTY,
    CONF_SETPOINT_MARGIN,
    CONF_SUPPLY_MAX,
    CONF_SUPPLY_MIN,
    CONF_SURFACE_FACTOR,
    CONF_TARGET_RETURN,
    LIMIT_MODES,
    ROOM_AREA,
    ROOM_SCHEDULE,
)
from .control import TARGET_MAX, TARGET_MIN
from .controller import controlled_rooms, has_thermostats
from .entity import DegreeDealerRoomEntity, DegreeDealerSettingEntity

PARALLEL_UPDATES = 0

# entity key -> RoomControl field
FIELDS = {"day_temperature": "comfort", "reduced_temperature": "reduced"}

_TEMPERATURE = (UnitOfTemperature.CELSIUS, NumberDeviceClass.TEMPERATURE)
_DIFFERENCE = (UnitOfTemperature.KELVIN, NumberDeviceClass.TEMPERATURE_DELTA)
# the settings with a value: lowest, highest and step as in config_flow.py, the unit ($: the currency)
SETTINGS = (
    (CONF_AWAY_TEMPERATURE, (5, 25, 0.5), *_TEMPERATURE),
    (CONF_HOLIDAY_TEMPERATURE, (5, 25, 0.5), *_TEMPERATURE),
    (CONF_MIN_SAVING, (0, 1000, 0.1), "$", None),
    (CONF_MAX_SETBACK, (0.5, 10, 0.5), *_DIFFERENCE),
    (CONF_MIN_ROOM_TEMP, (5, 25, 0.5), *_TEMPERATURE),
    (CONF_SETPOINT_MARGIN, (0.1, 1.0, 0.1), *_DIFFERENCE),
    (CONF_SURFACE_FACTOR, (0.5, 0.95, 0.05), None, None),
    (CONF_RECOVERY_RETURN_RISE, (0, 30, 0.5), *_DIFFERENCE),
    (CONF_HEAT_PRICE, (0, 100, 0.01), "$/kWh", None),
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
CONTROL_SETTINGS = (CONF_AWAY_TEMPERATURE, CONF_HOLIDAY_TEMPERATURE)


async def async_setup_entry(
    hass: HomeAssistant, entry: DegreeDealerConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    mode = coordinator.options[CONF_CONTROL_MODE]
    async_add_entities(
        SettingNumber(coordinator, key, *limits, unit.replace("$", hass.config.currency) if unit else None, device_class)
        for key, limits, unit, device_class in SETTINGS
        if (key not in CONTROL_SETTINGS or has_thermostats(coordinator.options))
        and (key not in LIMIT_MODES or LIMIT_MODES[key] == mode)
    )
    async_add_entities(
        RoomTemperature(coordinator, room[ROOM_AREA], key)
        for room in controlled_rooms(coordinator.options)
        for key in FIELDS
        # without a schedule the reduced temperature is never used
        if key == "day_temperature" or room.get(ROOM_SCHEDULE)
    )


class RoomTemperature(DegreeDealerRoomEntity, NumberEntity):
    _attr_device_class = NumberDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_native_min_value = TARGET_MIN
    _attr_native_max_value = TARGET_MAX
    _attr_native_step = 0.5
    _attr_mode = NumberMode.BOX
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, area_id: str, key: str) -> None:  # type: ignore[no-untyped-def]
        super().__init__(coordinator, area_id, key)
        self._field = FIELDS[key]

    @property
    def native_value(self) -> float | None:
        return getattr(self.room, self._field)

    async def async_set_native_value(self, value: float) -> None:
        await self.controller.async_set_temperature(self.area_id, self._field, value)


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
        return float(self.setting)

    async def async_set_native_value(self, value: float) -> None:
        await self._async_set_setting(int(value) if self._attr_translation_key == CONF_METER_LAG else value)
