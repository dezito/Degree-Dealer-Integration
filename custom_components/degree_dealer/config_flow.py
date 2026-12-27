"""Config and options flow: heating plant, rooms, meter data and economy."""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant import data_entry_flow
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers import area_registry as ar, selector

from .const import (
    CONF_ACONTO_PER_MONTH,
    CONF_AREAS,
    CONF_AWAY_TEMPERATURE,
    CONF_CONTROL_MODE,
    CONF_DASHBOARD,
    CONF_EXPECTED_RETURN,
    CONF_FIXED_CHARGES_PER_YEAR,
    CONF_HEAT_ENERGY,
    CONF_HEAT_PRICE,
    CONF_HOLIDAY_TEMPERATURE,
    CONF_MANUAL_UA,
    CONF_MAX_SETBACK,
    CONF_METER_LAG,
    CONF_MIN_ROOM_TEMP,
    CONF_SURFACE_FACTOR,
    CONF_MIN_SAVING,
    CONF_NIGHT_END,
    CONF_NIGHT_START,
    CONF_OUTDOOR,
    CONF_PRESENCE,
    CONF_RECOVERY_MODE,
    CONF_RECOVERY_RETURN_RISE,
    CONF_REGULATION,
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
    CONF_WEATHER,
    CONTROL_KEYS,
    CONTROL_MODES,
    DEFAULT_NAME,
    DOMAIN,
    ECONOMY_KEYS,
    METER_KEYS,
    PLANT_KEYS,
    ROOM_AREA,
    ROOM_CLIMATES,
    ROOM_CONTROL,
    ROOM_ENTITY_KEYS,
    ROOM_EXCLUDE,
    ROOM_HUMIDITY,
    ROOM_MOTION,
    ROOM_OPENINGS,
    ROOM_SCHEDULE,
    ROOM_TEMPERATURES,
    ROOM_VALVES,
    default_options,
)
from .control import RECOVERY_MODES
from .discovery import discover_room


def _entity(domain: str | list[str], multiple: bool = False) -> selector.EntitySelector:
    return selector.EntitySelector(selector.EntitySelectorConfig(domain=domain, multiple=multiple))


def _number(minimum: float, maximum: float, step: float, unit: str | None = None) -> selector.NumberSelector:
    config = selector.NumberSelectorConfig(min=minimum, max=maximum, step=step, mode=selector.NumberSelectorMode.BOX)
    if unit:
        config["unit_of_measurement"] = unit
    return selector.NumberSelector(config)


def _suggested(options: dict[str, Any], key: str) -> dict[str, Any]:
    """Optional fields use a suggested value, so the user can clear them again."""
    return {"suggested_value": options.get(key)}


# the fields of one control mode are shown only in that mode (Home Assistant 2026.11+). A hidden field is left out of
# user_input; it keeps its saved value, so a limit the user set is still there when the mode is chosen again
RETURN_MODE = {"field": CONF_CONTROL_MODE, "value": "return"}
SUPPLY_MODE = {"field": CONF_CONTROL_MODE, "value": "supply"}
RETURN_MODE_KEYS = (CONF_RETURN_LIMIT, CONF_RETURN_LIMIT_MIN, CONF_RETURN_LIMIT_MAX)
SUPPLY_MODE_KEYS = (CONF_SUPPLY_REFERENCE, CONF_SUPPLY_MIN, CONF_SUPPLY_MAX)


def _shown_plant_keys(mode: Any) -> tuple[str, ...]:
    """The plant page's fields shown in this control mode (the same conditions as RETURN_MODE / SUPPLY_MODE)."""
    hidden = (RETURN_MODE_KEYS if mode != "return" else ()) + (SUPPLY_MODE_KEYS if mode != "supply" else ())
    return tuple(key for key in PLANT_KEYS if key not in hidden)


def _replace(options: dict[str, Any], keys: tuple[str, ...], user_input: dict[str, Any]) -> None:
    """A cleared optional field is missing from user_input and must disappear from the options."""
    for key in keys:
        options.pop(key, None)
    options.update(user_input)


def _limits_reversed(user_input: dict[str, Any]) -> bool:
    """The lowest limit of the chosen control mode is not below its highest (only the fields of that mode are checked: the
    other mode's are hidden and keep what was saved)."""
    mode = user_input.get(CONF_CONTROL_MODE)
    lowest, highest = (
        (CONF_RETURN_LIMIT_MIN, CONF_RETURN_LIMIT_MAX) if mode == "return" else (CONF_SUPPLY_MIN, CONF_SUPPLY_MAX)
    )
    return lowest in user_input and highest in user_input and float(user_input[lowest]) >= float(user_input[highest])


class _HeatingSteps:
    """Steps shared by the config flow and the options flow."""

    _options: dict[str, Any]
    _room_queue: list[str]
    _rooms: list[dict[str, Any]]

    async def _async_finish(self) -> ConfigFlowResult:
        raise NotImplementedError

    async def async_step_plant(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input[CONF_SUPPLY] == user_input[CONF_RETURN]:
                errors["base"] = "same_entity"
            elif not user_input.get(CONF_OUTDOOR) and not user_input.get(CONF_WEATHER):
                errors["base"] = "outdoor_required"
            elif _limits_reversed(user_input):
                errors["base"] = "limits_reversed"
            else:
                _replace(self._options, _shown_plant_keys(user_input.get(CONF_CONTROL_MODE)), user_input)
                return await self.async_step_rooms()
        options = {**self._options, **(user_input or {})}
        schema = vol.Schema(
            {
                vol.Required(CONF_SUPPLY, description=_suggested(options, CONF_SUPPLY)): _entity("sensor"),
                vol.Required(CONF_RETURN, description=_suggested(options, CONF_RETURN)): _entity("sensor"),
                vol.Optional(CONF_OUTDOOR, description=_suggested(options, CONF_OUTDOOR)): _entity("sensor"),
                vol.Optional(CONF_WEATHER, description=_suggested(options, CONF_WEATHER)): _entity("weather"),
                vol.Optional(CONF_SUN, description=_suggested(options, CONF_SUN)): selector.EntitySelector(
                    selector.EntitySelectorConfig(
                        domain="sensor", device_class=[SensorDeviceClass.POWER, SensorDeviceClass.IRRADIANCE]
                    )
                ),
                vol.Required(CONF_CONTROL_MODE, default=options[CONF_CONTROL_MODE]): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(CONTROL_MODES), translation_key=CONF_CONTROL_MODE, mode=selector.SelectSelectorMode.LIST
                    )
                ),
                data_entry_flow.Optional(
                    CONF_RETURN_LIMIT, description=_suggested(options, CONF_RETURN_LIMIT), visible=RETURN_MODE
                ): _entity(["sensor", "number", "input_number"]),
                data_entry_flow.Required(
                    CONF_RETURN_LIMIT_MIN, default=options[CONF_RETURN_LIMIT_MIN], visible=RETURN_MODE
                ): _number(10, 80, 1, "°C"),
                data_entry_flow.Required(
                    CONF_RETURN_LIMIT_MAX, default=options[CONF_RETURN_LIMIT_MAX], visible=RETURN_MODE
                ): _number(15, 90, 1, "°C"),
                data_entry_flow.Optional(
                    CONF_SUPPLY_REFERENCE, description=_suggested(options, CONF_SUPPLY_REFERENCE), visible=SUPPLY_MODE
                ): _entity(["sensor", "number", "input_number"]),
                data_entry_flow.Required(CONF_SUPPLY_MIN, default=options[CONF_SUPPLY_MIN], visible=SUPPLY_MODE): _number(10, 90, 1, "°C"),
                data_entry_flow.Required(CONF_SUPPLY_MAX, default=options[CONF_SUPPLY_MAX], visible=SUPPLY_MODE): _number(20, 130, 1, "°C"),
            }
        )
        return self.async_show_form(step_id="plant", data_schema=schema, errors=errors)  # type: ignore[attr-defined]

    async def async_step_rooms(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get(CONF_AREAS):
                self._room_queue = list(user_input[CONF_AREAS])
                self._rooms = []
                return await self.async_step_room()
            errors["base"] = "no_areas"
        current = [room[ROOM_AREA] for room in self._options.get(CONF_ROOMS, [])]
        schema = vol.Schema(
            {
                vol.Required(CONF_AREAS, description={"suggested_value": current or None}): selector.AreaSelector(
                    selector.AreaSelectorConfig(multiple=True)
                )
            }
        )
        return self.async_show_form(step_id="rooms", data_schema=schema, errors=errors)  # type: ignore[attr-defined]

    async def async_step_room(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """One page per area, filled in with what was found in the area (or chosen before)."""
        area_id = self._room_queue[0]
        area = ar.async_get(self.hass).async_get_area(area_id)  # type: ignore[attr-defined]
        name = area.name if area else area_id
        errors: dict[str, str] = {}
        if user_input is not None:
            if not user_input.get(ROOM_CLIMATES) and not user_input.get(ROOM_TEMPERATURES):
                errors["base"] = "room_empty"
            elif {item for room in self._rooms for item in room.get(ROOM_CLIMATES, [])} & set(user_input.get(ROOM_CLIMATES) or []):
                errors["base"] = "thermostat_twice"
            else:
                room = {ROOM_AREA: area_id, ROOM_EXCLUDE: bool(user_input.get(ROOM_EXCLUDE, False))}
                room.update({key: list(user_input.get(key) or []) for key in ROOM_ENTITY_KEYS})
                room[ROOM_CONTROL] = bool(user_input.get(ROOM_CONTROL, True))
                if user_input.get(ROOM_SCHEDULE):
                    room[ROOM_SCHEDULE] = user_input[ROOM_SCHEDULE]
                self._rooms.append(room)
                self._room_queue.pop(0)
                if self._room_queue:
                    return await self.async_step_room()
                self._options[CONF_ROOMS] = self._rooms
                return await self.async_step_meter()
        previous = next((room for room in self._options.get(CONF_ROOMS, []) if room[ROOM_AREA] == area_id), None)
        values = user_input or previous or discover_room(self.hass, area_id)  # type: ignore[attr-defined]
        domains = {
            ROOM_CLIMATES: "climate",
            ROOM_TEMPERATURES: "sensor",
            ROOM_VALVES: ["sensor", "number"],
            ROOM_OPENINGS: "binary_sensor",
            ROOM_MOTION: "binary_sensor",
            ROOM_HUMIDITY: "sensor",
        }
        fields: dict[Any, Any] = {
            vol.Optional(key, description={"suggested_value": values.get(key) or None}): _entity(domain, True)
            for key, domain in domains.items()
        }
        fields[vol.Required(ROOM_EXCLUDE, default=bool(values.get(ROOM_EXCLUDE, False)))] = selector.BooleanSelector()
        fields[vol.Required(ROOM_CONTROL, default=bool(values.get(ROOM_CONTROL, True)))] = selector.BooleanSelector()
        fields[vol.Optional(ROOM_SCHEDULE, description=_suggested(values, ROOM_SCHEDULE))] = _entity("schedule")
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="room", data_schema=vol.Schema(fields), errors=errors, description_placeholders={"room": name}
        )

    async def async_step_meter(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            user_input[CONF_METER_LAG] = int(user_input[CONF_METER_LAG])
            _replace(self._options, METER_KEYS, user_input)
            return await self.async_step_economy()
        options = self._options
        schema = vol.Schema(
            {
                vol.Optional(CONF_HEAT_ENERGY, description=_suggested(options, CONF_HEAT_ENERGY)): _entity("sensor"),
                vol.Required(CONF_METER_LAG, default=options[CONF_METER_LAG]): _number(0, 7, 1, "d"),
                vol.Optional(CONF_EXPECTED_RETURN, description=_suggested(options, CONF_EXPECTED_RETURN)): _entity(
                    ["sensor", "number", "input_number"]
                ),
                vol.Optional(CONF_RETURN_TARIFF, description=_suggested(options, CONF_RETURN_TARIFF)): _entity("sensor"),
                vol.Required(CONF_TARGET_RETURN, default=options[CONF_TARGET_RETURN]): _number(10, 80, 0.5, "°C"),
            }
        )
        return self.async_show_form(step_id="meter", data_schema=schema)  # type: ignore[attr-defined]

    async def async_step_economy(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input[CONF_NIGHT_START] == user_input[CONF_NIGHT_END]:
                errors["base"] = "night_empty"  # start = end would be a night of 24 hours
            else:
                _replace(self._options, ECONOMY_KEYS, user_input)
                return await self.async_step_control()
        options = {**self._options, **(user_input or {})}
        schema = vol.Schema(
            {
                vol.Required(CONF_HEAT_PRICE, default=options[CONF_HEAT_PRICE]): _number(0, 100, 0.01),
                vol.Required(CONF_RETURN_PENALTY, default=options[CONF_RETURN_PENALTY]): _number(0, 1000, 0.1),
                vol.Required(CONF_RECOVERY_RETURN_RISE, default=options[CONF_RECOVERY_RETURN_RISE]): _number(
                    0, 30, 0.5, "K"
                ),
                vol.Required(CONF_MIN_SAVING, default=options[CONF_MIN_SAVING]): _number(0, 1000, 0.1),
                vol.Required(CONF_MIN_ROOM_TEMP, default=options[CONF_MIN_ROOM_TEMP]): _number(5, 25, 0.5, "°C"),
                vol.Required(CONF_SURFACE_FACTOR, default=options[CONF_SURFACE_FACTOR]): _number(0.5, 0.95, 0.05),
                vol.Required(CONF_MAX_SETBACK, default=options[CONF_MAX_SETBACK]): _number(0.5, 10, 0.5, "K"),
                vol.Required(CONF_NIGHT_START, default=options[CONF_NIGHT_START]): selector.TimeSelector(),
                vol.Required(CONF_NIGHT_END, default=options[CONF_NIGHT_END]): selector.TimeSelector(),
                vol.Required(CONF_MANUAL_UA, default=options[CONF_MANUAL_UA]): _number(0, 5000, 1, "W/K"),
                vol.Required(CONF_SETPOINT_MARGIN, default=options[CONF_SETPOINT_MARGIN]): _number(0.1, 1.0, 0.1, "K"),
                vol.Required(CONF_ACONTO_PER_MONTH, default=options[CONF_ACONTO_PER_MONTH]): _number(0, 100000, 1),
                vol.Required(CONF_FIXED_CHARGES_PER_YEAR, default=options[CONF_FIXED_CHARGES_PER_YEAR]): _number(
                    0, 1000000, 1
                ),
            }
        )
        return self.async_show_form(step_id="economy", data_schema=schema, errors=errors)  # type: ignore[attr-defined]

    async def async_step_control(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """How the thermostats are controlled once the Control thermostats switch is on."""
        if user_input is not None:
            _replace(self._options, CONTROL_KEYS, user_input)
            return await self.async_step_dashboard()
        options = self._options
        schema = vol.Schema(
            {
                vol.Required(CONF_RECOVERY_MODE, default=options[CONF_RECOVERY_MODE]): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(RECOVERY_MODES), translation_key=CONF_RECOVERY_MODE, mode=selector.SelectSelectorMode.LIST
                    )
                ),
                vol.Required(CONF_REGULATION, default=options[CONF_REGULATION]): selector.BooleanSelector(),
                vol.Optional(CONF_PRESENCE, description=_suggested(options, CONF_PRESENCE)): _entity(
                    ["person", "group", "zone", "device_tracker", "binary_sensor", "input_boolean"]
                ),
                vol.Required(CONF_AWAY_TEMPERATURE, default=options[CONF_AWAY_TEMPERATURE]): _number(5, 25, 0.5, "°C"),
                vol.Required(CONF_HOLIDAY_TEMPERATURE, default=options[CONF_HOLIDAY_TEMPERATURE]): _number(5, 25, 0.5, "°C"),
            }
        )
        return self.async_show_form(step_id="control", data_schema=schema)  # type: ignore[attr-defined]

    async def async_step_dashboard(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._options[CONF_DASHBOARD] = bool(user_input[CONF_DASHBOARD])
            return await self._async_finish()
        schema = vol.Schema(
            {vol.Required(CONF_DASHBOARD, default=self._options[CONF_DASHBOARD]): selector.BooleanSelector()}
        )
        return self.async_show_form(step_id="dashboard", data_schema=schema)  # type: ignore[attr-defined]


class DegreeDealerConfigFlow(_HeatingSteps, ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._options = default_options()
        self._room_queue = []
        self._rooms = []
        self._title = DEFAULT_NAME

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return DegreeDealerOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._title = user_input[CONF_NAME]
            return await self.async_step_plant()
        schema = vol.Schema({vol.Required(CONF_NAME, default=DEFAULT_NAME): str})
        return self.async_show_form(step_id="user", data_schema=schema)

    async def _async_finish(self) -> ConfigFlowResult:
        return self.async_create_entry(title=self._title, data={}, options=self._options)


def _merge_rooms(before: list[dict[str, Any]], chosen: list[dict[str, Any]], current: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rooms chosen, with each setting not changed in the flow as it is now."""
    defaults = {ROOM_CONTROL: True, ROOM_EXCLUDE: False, **{key: [] for key in ROOM_ENTITY_KEYS}}

    def value(room: dict[str, Any], key: str) -> Any:
        return room.get(key, defaults.get(key))

    old, now = ({room[ROOM_AREA]: room for room in rooms} for rooms in (before, current))
    merged = []
    for room in chosen:
        area_id = room[ROOM_AREA]
        if area_id in old and area_id in now:
            keys = room.keys() | old[area_id].keys() | now[area_id].keys()
            room = {key: value(now[area_id] if value(room, key) == value(old[area_id], key) else room, key) for key in keys}
            room = {key: item for key, item in room.items() if item is not None}
        merged.append(room)
    return merged


class DegreeDealerOptionsFlow(_HeatingSteps, OptionsFlow):
    def __init__(self) -> None:
        self._room_queue = []
        self._rooms = []

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        self._options = {**default_options(), **self.config_entry.options}
        self._before = dict(self._options)
        return await self.async_step_plant()

    async def _async_finish(self) -> ConfigFlowResult:
        # only what was changed here: a setting changed on the dashboard meanwhile stays
        data = {**default_options(), **self.config_entry.options}
        for key in self._before.keys() | self._options.keys():
            if self._options.get(key) == self._before.get(key):
                continue
            if key == CONF_ROOMS:
                data[key] = _merge_rooms(self._before.get(key, []), self._options[key], data.get(key, []))
            elif key in self._options:
                data[key] = self._options[key]
            else:
                data.pop(key, None)
        return self.async_create_entry(data=data)
