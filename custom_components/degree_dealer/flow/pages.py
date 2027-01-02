"""Pages shared by the config flow and the options flow."""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant import data_entry_flow
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT
from homeassistant.helpers import area_registry as ar, entity_registry as er, selector

from ..const import (
    CONF_ACONTO_PER_MONTH,
    CONF_AREAS,
    CONF_CONTROL_MODE,
    CONF_DASHBOARD,
    CONF_EXPECTED_RETURN,
    CONF_FIXED_CHARGES_PER_YEAR,
    CONF_HEAT_ENERGY,
    CONF_HEAT_PRICE,
    CONF_MANUAL_UA,
    CONF_MAX_SETBACK,
    CONF_METER_LAG,
    CONF_MIN_ROOM_TEMP,
    CONF_SURFACE_FACTOR,
    CONF_MIN_SAVING,
    CONF_OUTDOOR,
    CONF_POWER_PRICE,
    CONF_PRESENCE,
    CONF_RECOVERY_RETURN_RISE,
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
    CONF_FUEL_PRICE,
    CONF_BOILER,
    CONF_HEAT_PER_UNIT,
    HEAT_PER_UNIT,
    CONF_HEAT_SOURCE,
    CONTROL_MODES,
    CONTROL_RETURN,
    HEAT_SOURCES,
    SOURCE_CONTROL,
    SOURCE_DISTRICT,
    SOURCE_SETTINGS,
    heat_per_unit,
    heat_price,
    DOMAIN,
    ECONOMY_KEYS,
    METER_KEYS,
    ROOM_AREA,
    ROOM_CLIMATES,
    ROOM_CONTROL,
    ROOM_ENTITY_KEYS,
    ROOM_EXCLUDE,
    ROOM_HEATER,
    ROOM_HEATER_EFFICIENCY,
    ROOM_HEATER_KEYS,
    ROOM_HEATER_METER,
    ROOM_HEATER_POWER,
    ROOM_HUMIDITY,
    ROOM_MOTION,
    ROOM_OPENINGS,
    ROOM_PRESENCE,
    ROOM_TEMPERATURES,
    ROOM_VALVE_CONTROL,
    ROOM_VALVES,
    presence_entities,
)
from ..discovery import discover_room
from ..meters import TO_KWH
from ..valves import room_valves, writable
from .schema import (
    RETURN_MODE,
    SUPPLY_MODE,
    _entity,
    _limits_reversed,
    _number,
    _replace,
    _shown_plant_keys,
    _suggested,
)

# the flow's pages in order: the config flow shows them all, the options flow the ones chosen in its menu
PAGES = ("plant", "rooms", "meter", "economy", "control", "dashboard")


class _HeatingSteps:
    """Steps shared by the config flow and the options flow."""

    _options: dict[str, Any]
    _pages: list[str]
    _room_queue: list[str]
    _rooms: list[dict[str, Any]]

    async def _async_finish(self) -> ConfigFlowResult:
        raise NotImplementedError

    async def _async_next_page(self) -> ConfigFlowResult:
        """The next page still to be shown, else the flow is finished."""
        if self._pages:
            return await getattr(self, f"async_step_{self._pages.pop(0)}")()
        return await self._async_finish()

    def _also_ask(self, *pages: str) -> None:
        """Pages a change on this one needs (in the flow's order), unless they are coming anyway."""
        self._pages = sorted({*self._pages, *pages}, key=PAGES.index)

    def _is_own(self, entity_id: str | None) -> bool:
        """One of Degree Dealer's own entities: it would control itself."""
        known = er.async_get(self.hass).async_get(entity_id) if entity_id else None  # type: ignore[attr-defined]
        return known is not None and known.platform == DOMAIN

    async def async_step_plant(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            source = user_input[CONF_HEAT_SOURCE]
            if source != SOURCE_DISTRICT and user_input[CONF_CONTROL_MODE] == CONTROL_RETURN:
                # only district heating is controlled by a return limit: what this source usually has
                user_input = {**user_input, CONF_CONTROL_MODE: SOURCE_CONTROL[source]}
            supply, back = user_input.get(CONF_SUPPLY), user_input.get(CONF_RETURN)
            if source == SOURCE_DISTRICT and not (supply and back):
                errors["base"] = "plant_sensors_required"
            elif supply and supply == back:
                errors["base"] = "same_entity"
            elif not user_input.get(CONF_OUTDOOR) and not user_input.get(CONF_WEATHER):
                errors["base"] = "outdoor_required"
            elif any(self._is_own(user_input.get(key)) for key in (CONF_RETURN_LIMIT, CONF_SUPPLY_REFERENCE, CONF_BOILER)):
                errors["base"] = "own_entity"
            elif (boiler := user_input.get(CONF_BOILER)) and boiler in {room.get(ROOM_HEATER) for room in self._options.get(CONF_ROOMS, [])}:
                # the same check as the room's page: the plant page can be saved alone (options menu)
                errors["base"] = "boiler_taken"
            elif _limits_reversed(user_input):
                errors["base"] = "limits_reversed"
            else:
                if source != self._options[CONF_HEAT_SOURCE]:
                    # of the source before: asked again, with the fields the new source has
                    self._options.pop(CONF_FUEL_PRICE, None)
                    self._options.pop(CONF_HEAT_PER_UNIT, None)
                    self._also_ask("meter", "economy")
                _replace(self._options, _shown_plant_keys(user_input.get(CONF_CONTROL_MODE)), user_input)
                return await self._async_next_page()
        options = {**self._options, **(user_input or {})}
        schema = vol.Schema(
            {
                vol.Required(CONF_HEAT_SOURCE, default=options[CONF_HEAT_SOURCE]): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(HEAT_SOURCES), translation_key=CONF_HEAT_SOURCE, mode=selector.SelectSelectorMode.LIST
                    )
                ),
                data_entry_flow.Optional(
                    CONF_BOILER,
                    description=_suggested(options, CONF_BOILER),
                    visible={"field": CONF_HEAT_SOURCE, "operator": "not_eq", "value": SOURCE_DISTRICT},
                ): _entity(["switch", "input_boolean"]),
                # required for district heating only (checked above)
                vol.Optional(CONF_SUPPLY, description=_suggested(options, CONF_SUPPLY)): _entity("sensor"),
                vol.Optional(CONF_RETURN, description=_suggested(options, CONF_RETURN)): _entity("sensor"),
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
            elif {item for room in self._rooms for item in room.get(ROOM_VALVES, []) if writable(item)} & set(user_input.get(ROOM_VALVES) or []):
                errors["base"] = "valve_twice"
            elif (heater := user_input.get(ROOM_HEATER)) and (
                # a radiator thermostat cannot be the extra heat source too, and one source belongs to one room
                heater == self._options.get(CONF_BOILER)
                or heater in {item for room in self._rooms for item in (*room.get(ROOM_CLIMATES, []), room.get(ROOM_HEATER))}
                or heater in (user_input.get(ROOM_CLIMATES) or [])
                or self._is_own(heater)
            ):
                errors["base"] = "heater_taken"
            elif set(user_input.get(ROOM_CLIMATES) or []) & {room.get(ROOM_HEATER) for room in self._rooms}:
                errors["base"] = "heater_taken"
            else:
                room = {ROOM_AREA: area_id, ROOM_EXCLUDE: bool(user_input.get(ROOM_EXCLUDE, False))}
                room.update({key: list(user_input.get(key) or []) for key in ROOM_ENTITY_KEYS})
                room[ROOM_CONTROL] = bool(user_input.get(ROOM_CONTROL, True))
                before = next((item for item in self._options.get(CONF_ROOMS, []) if item[ROOM_AREA] == area_id), {})
                if before.get(ROOM_VALVE_CONTROL) and room_valves(room):
                    room[ROOM_VALVE_CONTROL] = True
                if heater:
                    if before.get(ROOM_HEATER) == heater:
                        room.update({key: before[key] for key in ROOM_HEATER_KEYS if key in before})
                    room[ROOM_HEATER] = heater
                self._rooms.append(room)
                return await (self.async_step_heater() if heater else self._async_next_room())
        previous = next((room for room in self._options.get(CONF_ROOMS, []) if room[ROOM_AREA] == area_id), None)
        values = user_input or previous or discover_room(self.hass, area_id)  # type: ignore[attr-defined]
        domains = {
            ROOM_CLIMATES: "climate",
            ROOM_TEMPERATURES: "sensor",
            ROOM_VALVES: ["sensor", "number", "valve"],
            ROOM_OPENINGS: "binary_sensor",
            ROOM_MOTION: "binary_sensor",
            ROOM_HUMIDITY: "sensor",
            # the same kinds as the house's presence (async_step_control)
            ROOM_PRESENCE: ["person", "group", "zone", "device_tracker", "binary_sensor", "input_boolean"],
        }
        fields: dict[Any, Any] = {
            vol.Optional(key, description={"suggested_value": values.get(key) or None}): _entity(domain, True)
            for key, domain in domains.items()
        }
        fields[vol.Optional(ROOM_HEATER, description=_suggested(values, ROOM_HEATER))] = _entity(["switch", "input_boolean", "climate"])
        fields[vol.Required(ROOM_EXCLUDE, default=bool(values.get(ROOM_EXCLUDE, False)))] = selector.BooleanSelector()
        fields[vol.Required(ROOM_CONTROL, default=bool(values.get(ROOM_CONTROL, True)))] = selector.BooleanSelector()
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="room", data_schema=vol.Schema(fields), errors=errors, description_placeholders={"room": name}
        )

    async def _async_next_room(self) -> ConfigFlowResult:
        self._room_queue.pop(0)
        if self._room_queue:
            return await self.async_step_room()
        had_heater = self._has_heater
        self._options[CONF_ROOMS] = self._rooms
        if self._has_heater and not had_heater:
            self._also_ask("economy")  # the price of power is asked there only with an extra heat source
        return await self._async_next_page()

    async def async_step_heater(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The extra heat source chosen on the room's page."""
        room = self._rooms[-1]
        if user_input is not None:
            for key in ROOM_HEATER_KEYS[1:]:
                room.pop(key, None)
            room.update(user_input)
            return await self._async_next_room()
        area = ar.async_get(self.hass).async_get_area(room[ROOM_AREA])  # type: ignore[attr-defined]
        schema = vol.Schema(
            {
                vol.Required(ROOM_HEATER_EFFICIENCY, default=room.get(ROOM_HEATER_EFFICIENCY, 1.0)): _number(0.5, 6, 0.1),
                vol.Required(ROOM_HEATER_POWER, default=room.get(ROOM_HEATER_POWER, 0)): _number(0, 20000, 10, "W"),
                vol.Optional(ROOM_HEATER_METER, description=_suggested(room, ROOM_HEATER_METER)): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor", device_class=[SensorDeviceClass.ENERGY, SensorDeviceClass.POWER])
                ),
            }
        )
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="heater", data_schema=schema, description_placeholders={"room": area.name if area else room[ROOM_AREA]}
        )

    async def async_step_meter(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            user_input[CONF_METER_LAG] = int(user_input[CONF_METER_LAG])
            _replace(self._options, self._shown(METER_KEYS), user_input)
            return await self._async_next_page()
        options = self._options
        per_unit = options.get(CONF_HEAT_PER_UNIT) or HEAT_PER_UNIT.get(options[CONF_HEAT_SOURCE], 1.0)
        if not options.get(CONF_HEAT_PER_UNIT) and (meter := self.hass.states.get(options.get(CONF_HEAT_ENERGY) or "")) is not None:  # type: ignore[attr-defined]
            if meter.attributes.get(ATTR_UNIT_OF_MEASUREMENT) in TO_KWH:
                per_unit = 1.0  # the meter from before the source was changed: it has counted heat until now
        schema = vol.Schema(
            {
                vol.Optional(CONF_HEAT_ENERGY, description=_suggested(options, CONF_HEAT_ENERGY)): _entity("sensor"),
                vol.Required(CONF_HEAT_PER_UNIT, default=per_unit): _number(0.1, 50, 0.1, "kWh"),
                vol.Required(CONF_METER_LAG, default=options[CONF_METER_LAG]): _number(0, 7, 1, "d"),
                vol.Optional(CONF_EXPECTED_RETURN, description=_suggested(options, CONF_EXPECTED_RETURN)): _entity(
                    ["sensor", "number", "input_number"]
                ),
                vol.Optional(CONF_RETURN_TARIFF, description=_suggested(options, CONF_RETURN_TARIFF)): _entity("sensor"),
                vol.Required(CONF_TARGET_RETURN, default=options[CONF_TARGET_RETURN]): _number(10, 80, 0.5, "°C"),
            }
        )
        return self.async_show_form(step_id="meter", data_schema=self._for_source(schema))  # type: ignore[attr-defined]

    def _shown(self, keys: tuple[str, ...]) -> tuple[str, ...]:
        """The fields the heat source has; a hidden one keeps its saved value."""
        source = self._options[CONF_HEAT_SOURCE]
        tariff = (CONF_EXPECTED_RETURN, CONF_RETURN_TARIFF) if source != SOURCE_DISTRICT else ()
        return tuple(key for key in keys if source in SOURCE_SETTINGS.get(key, HEAT_SOURCES) and key not in tariff)

    def _for_source(self, schema: vol.Schema) -> vol.Schema:
        shown = self._shown(tuple(str(key) for key in schema.schema))
        return vol.Schema({key: item for key, item in schema.schema.items() if str(key) in shown})

    @property
    def _has_heater(self) -> bool:
        return any(room.get(ROOM_HEATER) for room in self._options.get(CONF_ROOMS, []))

    async def async_step_economy(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            # the price of power is only asked for with an extra heat source; else it keeps its value
            _replace(self._options, self._shown((*ECONOMY_KEYS, CONF_POWER_PRICE) if self._has_heater else ECONOMY_KEYS), user_input)
            return await self._async_next_page()
        options = self._options
        schema = vol.Schema(
            {
                vol.Required(CONF_HEAT_PRICE, default=options[CONF_HEAT_PRICE]): _number(0, 100, 0.01),
                vol.Required(
                    CONF_FUEL_PRICE, default=options.get(CONF_FUEL_PRICE, round(heat_price(options) * heat_per_unit(options), 2))
                ): _number(0, 1000, 0.01),
                vol.Required(CONF_RETURN_PENALTY, default=options[CONF_RETURN_PENALTY]): _number(0, 1000, 0.1),
                vol.Required(CONF_RECOVERY_RETURN_RISE, default=options[CONF_RECOVERY_RETURN_RISE]): _number(
                    0, 30, 0.5, "K"
                ),
                vol.Required(CONF_MIN_SAVING, default=options[CONF_MIN_SAVING]): _number(0, 1000, 0.1),
                vol.Required(CONF_MIN_ROOM_TEMP, default=options[CONF_MIN_ROOM_TEMP]): _number(5, 25, 0.5, "°C"),
                vol.Required(CONF_SURFACE_FACTOR, default=options[CONF_SURFACE_FACTOR]): _number(0.5, 0.95, 0.05),
                vol.Required(CONF_MAX_SETBACK, default=options[CONF_MAX_SETBACK]): _number(0.5, 10, 0.5, "K"),
                vol.Required(CONF_MANUAL_UA, default=options[CONF_MANUAL_UA]): _number(0, 5000, 1, "W/K"),
                vol.Required(CONF_SETPOINT_MARGIN, default=options[CONF_SETPOINT_MARGIN]): _number(0.1, 1.0, 0.1, "K"),
                vol.Required(CONF_ACONTO_PER_MONTH, default=options[CONF_ACONTO_PER_MONTH]): _number(0, 100000, 1),
                vol.Required(CONF_FIXED_CHARGES_PER_YEAR, default=options[CONF_FIXED_CHARGES_PER_YEAR]): _number(
                    0, 1000000, 1
                ),
            }
        )
        if self._has_heater:
            schema = vol.Schema(
                {
                    vol.Optional(CONF_POWER_PRICE, description=_suggested(options, CONF_POWER_PRICE)): _entity(["sensor", "number", "input_number"]),
                    **schema.schema,
                }
            )
        return self.async_show_form(step_id="economy", data_schema=self._for_source(schema))  # type: ignore[attr-defined]

    async def async_step_control(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Who lives in the house, for the control of the thermostats. The other settings of it are entities."""
        if user_input is not None:
            _replace(self._options, CONTROL_KEYS, user_input)
            return await self._async_next_page()
        options = self._options
        schema = vol.Schema(
            {
                vol.Optional(CONF_PRESENCE, description={"suggested_value": presence_entities(options)}): _entity(
                    ["person", "group", "zone", "device_tracker", "binary_sensor", "input_boolean"], multiple=True
                ),
            }
        )
        return self.async_show_form(step_id="control", data_schema=schema)  # type: ignore[attr-defined]

    async def async_step_dashboard(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._options[CONF_DASHBOARD] = bool(user_input[CONF_DASHBOARD])
            return await self._async_next_page()
        schema = vol.Schema(
            {vol.Required(CONF_DASHBOARD, default=self._options[CONF_DASHBOARD]): selector.BooleanSelector()}
        )
        return self.async_show_form(step_id="dashboard", data_schema=schema)  # type: ignore[attr-defined]
