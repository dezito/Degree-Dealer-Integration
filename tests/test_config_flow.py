"""Config flow, options flow and finding the entities of an area."""
from __future__ import annotations

import pytest

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData

from custom_components.degree_dealer.const import (
    CONF_AREAS,
    CONF_CONTROL_MODE,
    CONF_HEAT_PRICE,
    CONF_OUTDOOR,
    CONF_RETURN,
    CONF_RETURN_LIMIT,
    CONF_RETURN_LIMIT_MAX,
    CONF_RETURN_LIMIT_MIN,
    CONF_ROOMS,
    CONF_SUPPLY,
    CONF_SUPPLY_MAX,
    CONF_SUPPLY_MIN,
    CONF_SUPPLY_REFERENCE,
    DOMAIN,
    ROOM_AREA,
    ROOM_CLIMATES,
    ROOM_EXCLUDE,
    ROOM_HUMIDITY,
    ROOM_MOTION,
    ROOM_OPENINGS,
    ROOM_TEMPERATURES,
    ROOM_VALVES,
    default_options,
)
from custom_components.degree_dealer.discovery import discover_room

from .conftest import OUTDOOR, RETURN, SUPPLY, set_plant


async def _options(hass: HomeAssistant, entry, page: str = "all"):  # type: ignore[no-untyped-def]
    """The options flow, with a page (or all of them) chosen in its menu."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU and result["step_id"] == "init"
    return await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": page})


def _suggested(result, key: str):
    for field in result["data_schema"].schema:
        if field == key:
            return field.description["suggested_value"]
    raise KeyError(key)


async def test_discover_room_finds_everything_in_the_area(hass: HomeAssistant, areas: dict[str, str]) -> None:
    found = discover_room(hass, areas["living"])
    assert found[ROOM_CLIMATES] == ["climate.living_trv"]
    # the thermostat's own temperature sensor is left out, the room sensor is used
    assert found[ROOM_TEMPERATURES] == ["sensor.living_temperature"]
    assert found[ROOM_VALVES] == ["sensor.living_heating_power"]
    assert found[ROOM_OPENINGS] == ["binary_sensor.living_window"]
    assert found[ROOM_MOTION] == ["binary_sensor.living_motion"]
    assert found[ROOM_HUMIDITY] == ["sensor.living_humidity"]
    assert discover_room(hass, areas["bath"])[ROOM_CLIMATES] == ["climate.bath_trv"]


async def test_full_config_flow(hass: HomeAssistant, areas: dict[str, str]) -> None:
    set_plant(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["step_id"] == "user"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"name": "House"})
    assert result["step_id"] == "plant"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SUPPLY: SUPPLY, CONF_RETURN: SUPPLY, CONF_OUTDOOR: OUTDOOR, "supply_min_temperature": 20, "supply_max_temperature": 80}
    )
    assert result["errors"] == {"base": "same_entity"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SUPPLY: SUPPLY, CONF_RETURN: RETURN, "supply_min_temperature": 20, "supply_max_temperature": 80}
    )
    assert result["errors"] == {"base": "outdoor_required"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SUPPLY: SUPPLY, CONF_RETURN: RETURN, CONF_OUTDOOR: OUTDOOR, "supply_min_temperature": 20, "supply_max_temperature": 80}
    )
    assert result["step_id"] == "rooms"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_AREAS: [areas["living"], areas["bath"]]})
    assert result["step_id"] == "room"
    assert result["description_placeholders"] == {"room": "Living room"}
    assert _suggested(result, ROOM_TEMPERATURES) == ["sensor.living_temperature"]
    assert _suggested(result, ROOM_OPENINGS) == ["binary_sensor.living_window"]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            ROOM_CLIMATES: ["climate.living_trv"],
            ROOM_TEMPERATURES: ["sensor.living_temperature"],
            ROOM_VALVES: ["sensor.living_heating_power"],
            ROOM_OPENINGS: ["binary_sensor.living_window"],
            ROOM_EXCLUDE: False,
        },
    )
    assert result["description_placeholders"] == {"room": "Bathroom"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {ROOM_EXCLUDE: True})
    assert result["errors"] == {"base": "room_empty"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {ROOM_CLIMATES: ["climate.bath_trv"], ROOM_EXCLUDE: True}
    )
    assert result["step_id"] == "meter"
    hass.states.async_set("sensor.motivation_tariff", "neutral", {"return_temp_basis": "annual"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"meter_lag_days": 1, "target_return_temperature": 35, "return_tariff_entity_id": "sensor.motivation_tariff"}
    )
    assert result["step_id"] == "economy"
    economy = {key: value for key, value in default_options().items() if key in result["data_schema"].schema}
    assert (economy["setpoint_margin"], economy["surface_temperature_factor"]) == (0.3, 0.7)
    # the mould check's temperature factor stays within what a corner can be
    with pytest.raises(InvalidData):
        await hass.config_entries.flow.async_configure(result["flow_id"], {**economy, "surface_temperature_factor": 1.2})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**economy, CONF_HEAT_PRICE: 0.9, "setpoint_margin": 0.5, "surface_temperature_factor": 0.6}
    )
    assert result["step_id"] == "control"
    assert [str(key) for key in result["data_schema"].schema] == ["presence_entity_id"]  # the rest is on the dashboard
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"presence_entity_id": ["zone.home", "person.a"]})
    assert result["step_id"] == "dashboard"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"dashboard": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"]["dashboard"] is False
    assert result["title"] == "House"
    options = result["options"]
    assert options[CONF_HEAT_PRICE] == 0.9
    assert options["meter_lag_days"] == 1
    assert options["return_tariff_entity_id"] == "sensor.motivation_tariff"
    assert options["setpoint_margin"] == 0.5
    assert options["surface_temperature_factor"] == 0.6
    assert [room[ROOM_AREA] for room in options[CONF_ROOMS]] == [areas["living"], areas["bath"]]
    assert (options["recovery_mode"], options["presence_entity_id"]) == ("steps", ["zone.home", "person.a"])
    assert options[CONF_ROOMS][0]["control_thermostats"] is True
    assert options[CONF_ROOMS][0][ROOM_MOTION] == []
    assert options[CONF_ROOMS][1][ROOM_EXCLUDE] is True


async def test_options_flow_keeps_the_rooms_and_clears_a_field(hass: HomeAssistant, entry, areas) -> None:
    set_plant(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    result = await _options(hass, entry)
    assert result["step_id"] == "plant"
    # outdoor sensor removed, weather used instead
    hass.states.async_set("weather.home", "cloudy", {"temperature": 4.0, "temperature_unit": "°C"})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_SUPPLY: SUPPLY, CONF_RETURN: RETURN, "weather_entity_id": "weather.home", "supply_min_temperature": 25, "supply_max_temperature": 70},
    )
    assert result["step_id"] == "rooms"
    assert _suggested(result, CONF_AREAS) == [areas["living"], areas["bath"]]
    result = await hass.config_entries.options.async_configure(result["flow_id"], {CONF_AREAS: [areas["living"]]})
    # the room page shows what was chosen before, not what discovery finds
    assert _suggested(result, ROOM_MOTION) == ["binary_sensor.living_motion"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {ROOM_CLIMATES: ["climate.living_trv"], ROOM_EXCLUDE: False}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meter_lag_days": 0, "target_return_temperature": 32}
    )
    economy = {key: value for key, value in default_options().items() if key in result["data_schema"].schema}
    result = await hass.config_entries.options.async_configure(result["flow_id"], economy)
    assert result["step_id"] == "control"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {key: value for key, value in default_options().items() if key in result["data_schema"].schema}
    )
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"dashboard": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert CONF_OUTDOOR not in entry.options
    assert entry.options["weather_entity_id"] == "weather.home"
    assert len(entry.options[CONF_ROOMS]) == 1


async def _finish_options(hass: HomeAssistant, result, areas: dict[str, str]):
    """From the rooms page to the end of the options flow, with one room."""
    assert result["step_id"] == "rooms"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {CONF_AREAS: [areas["living"]]})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {ROOM_CLIMATES: ["climate.living_trv"], ROOM_EXCLUDE: False}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"meter_lag_days": 0, "target_return_temperature": 32}
    )
    economy = {key: value for key, value in default_options().items() if key in result["data_schema"].schema}
    result = await hass.config_entries.options.async_configure(result["flow_id"], economy)
    assert result["step_id"] == "control"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {key: value for key, value in default_options().items() if key in result["data_schema"].schema}
    )
    return await hass.config_entries.options.async_configure(result["flow_id"], {"dashboard": True})


async def test_the_plant_page_shows_the_fields_of_the_chosen_control_mode(hass: HomeAssistant, entry, areas) -> None:
    """Home Assistant 2026.11+ shows the return limit fields in return mode and the supply fields in supply mode."""
    set_plant(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    result = await _options(hass, entry)
    visible = {str(marker): marker.visible for marker in result["data_schema"].schema if getattr(marker, "visible", None) is not None}
    return_mode = {"field": CONF_CONTROL_MODE, "value": "return"}
    supply_mode = {"field": CONF_CONTROL_MODE, "value": "supply"}
    assert visible == {
        "boiler_entity_id": {"field": "heat_source", "operator": "not_eq", "value": "district_heating"},
        CONF_RETURN_LIMIT: return_mode,
        CONF_RETURN_LIMIT_MIN: return_mode,
        CONF_RETURN_LIMIT_MAX: return_mode,
        CONF_SUPPLY_REFERENCE: supply_mode,
        CONF_SUPPLY_MIN: supply_mode,
        CONF_SUPPLY_MAX: supply_mode,
    }

    # supply mode: the supply fields are saved; a return limit value sent anyway is hidden, so it is not saved and the
    # saved one is kept
    before = dict(entry.options)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_SUPPLY: SUPPLY, CONF_RETURN: RETURN, CONF_OUTDOOR: OUTDOOR, CONF_CONTROL_MODE: "supply",
            CONF_SUPPLY_MIN: 25, CONF_SUPPLY_MAX: 45, CONF_RETURN_LIMIT_MIN: 41,
        },
    )
    result = await _finish_options(hass, result, areas)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_CONTROL_MODE] == "supply"
    assert entry.options[CONF_SUPPLY_MIN] == 25 and entry.options[CONF_SUPPLY_MAX] == 45
    assert entry.options.get(CONF_RETURN_LIMIT_MIN) == before.get(CONF_RETURN_LIMIT_MIN) != 41
    assert entry.options.get(CONF_RETURN_LIMIT_MAX) == before.get(CONF_RETURN_LIMIT_MAX)


async def test_a_limit_of_a_mode_not_in_use_is_kept(hass: HomeAssistant, entry, areas) -> None:
    """Switching to no control and back to supply keeps the supply limits the user set (a hidden field keeps its value)."""
    set_plant(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    plant = {CONF_SUPPLY: SUPPLY, CONF_RETURN: RETURN, CONF_OUTDOOR: OUTDOOR}
    for user_input in (
        {**plant, CONF_CONTROL_MODE: "supply", CONF_SUPPLY_MIN: 25, CONF_SUPPLY_MAX: 45},
        {**plant, CONF_CONTROL_MODE: "none"},  # no limit field is shown, none is required
    ):
        result = await _options(hass, entry)
        result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
        result = await _finish_options(hass, result, areas)
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
    assert entry.options[CONF_CONTROL_MODE] == "none"
    assert entry.options[CONF_SUPPLY_MIN] == 25 and entry.options[CONF_SUPPLY_MAX] == 45

    # back to supply: the form offers the saved limits, not the defaults
    result = await _options(hass, entry)
    defaults = {str(marker): marker.default() for marker in result["data_schema"].schema if callable(marker.default)}
    assert defaults[CONF_SUPPLY_MAX] == 45 and defaults[CONF_SUPPLY_MIN] == 25


def _default(result, key: str):
    for field in result["data_schema"].schema:
        if field == key:
            return field.default()
    raise KeyError(key)


async def _to_the_plant_page(hass: HomeAssistant, entry):  # type: ignore[no-untyped-def]
    set_plant(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    result = await _options(hass, entry)
    assert result["step_id"] == "plant"
    return result


async def test_the_lowest_limit_must_be_below_the_highest(hass: HomeAssistant, entry, areas) -> None:
    result = await _to_the_plant_page(hass, entry)
    plant = {CONF_SUPPLY: SUPPLY, CONF_RETURN: RETURN, CONF_OUTDOOR: OUTDOOR}
    for mode, low, high in (("supply", CONF_SUPPLY_MIN, CONF_SUPPLY_MAX), ("return", CONF_RETURN_LIMIT_MIN, CONF_RETURN_LIMIT_MAX)):
        for lowest, highest in ((50, 40), (40, 40)):
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], {**plant, CONF_CONTROL_MODE: mode, low: lowest, high: highest}
            )
            assert (result["step_id"], result["errors"]) == ("plant", {"base": "limits_reversed"}), (mode, lowest, highest)
    # the other mode's limits are hidden and not checked: a saved pair that is reversed there does not stop this one
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**plant, CONF_CONTROL_MODE: "supply", CONF_SUPPLY_MIN: 25, CONF_SUPPLY_MAX: 45, CONF_RETURN_LIMIT_MIN: 60, CONF_RETURN_LIMIT_MAX: 20}
    )
    assert result["step_id"] == "rooms"


async def test_the_flow_keeps_what_is_set_on_the_dashboard(hass: HomeAssistant, entry, areas) -> None:
    ours = {
        "night_start_monday": "23:00:00", "night_end_monday": "05:00:00", "day_temperature_monday": 22.0,
        "away_periods": {"monday": [["08:00", "15:00"]]}, "recovery_mode": "direct", "holiday_temperature": 14.0,
        "room_regulation": False, "preheat": True, "notify_target": "notify.phone", "presence_entity_id": "zone.home",
    }
    hass.config_entries.async_update_entry(entry, options={**entry.options, **ours})
    result = await _to_the_plant_page(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SUPPLY: SUPPLY, CONF_RETURN: RETURN, CONF_OUTDOOR: OUTDOOR, CONF_CONTROL_MODE: "none"}
    )
    result = await hass.config_entries.options.async_configure(result["flow_id"], {CONF_AREAS: [areas["living"]]})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {ROOM_CLIMATES: ["climate.living_trv"], ROOM_EXCLUDE: False})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"meter_lag_days": 0, "target_return_temperature": 32})
    assert result["step_id"] == "economy" and not {str(key) for key in result["data_schema"].schema} & {"night_start", "night_end"}
    economy = {key: value for key, value in default_options().items() if key in result["data_schema"].schema}
    result = await hass.config_entries.options.async_configure(result["flow_id"], economy)
    assert result["step_id"] == "control"
    assert _suggested(result, "presence_entity_id") == ["zone.home"]  # one from before there could be several
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"presence_entity_id": ["zone.home"]})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"dashboard": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert {key: result["data"][key] for key in ours} == {**ours, "presence_entity_id": ["zone.home"]}


def test_room_settings_changed_on_the_dashboard_meanwhile_are_kept() -> None:
    from custom_components.degree_dealer.flow.options import _merge_rooms

    before = [{"area_id": "a", "climate_entity_ids": ["climate.a"]}, {"area_id": "b", "climate_entity_ids": ["climate.b"]}]
    current = [{**before[0], "control_thermostats": False}, {**before[1], "exclude_from_supply": True}]
    chosen = [
        {"area_id": "a", "climate_entity_ids": ["climate.a", "climate.c"], "control_thermostats": True, "exclude_from_supply": False},
        {"area_id": "b", "climate_entity_ids": ["climate.b"], "control_thermostats": True, "exclude_from_supply": False},
        {"area_id": "new", "climate_entity_ids": []},
    ]
    merged = _merge_rooms(before, chosen, current)
    assert merged[0]["climate_entity_ids"] == ["climate.a", "climate.c"]  # changed in the flow
    assert merged[0]["control_thermostats"] is False  # switched off on the dashboard meanwhile
    assert merged[1]["exclude_from_supply"] is True
    assert merged[2] == chosen[2]


async def test_a_thermostat_belongs_to_one_room(hass: HomeAssistant, entry, areas) -> None:
    set_plant(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    result = await _options(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SUPPLY: SUPPLY, CONF_RETURN: RETURN, CONF_OUTDOOR: OUTDOOR}
    )
    result = await hass.config_entries.options.async_configure(result["flow_id"], {CONF_AREAS: [areas["living"], areas["bath"]]})
    for _ in range(2):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {ROOM_CLIMATES: ["climate.living_trv"], ROOM_EXCLUDE: False}
        )
    assert result["step_id"] == "room" and result["errors"] == {"base": "thermostat_twice"}


async def _set_up(hass: HomeAssistant, entry) -> None:  # type: ignore[no-untyped-def]
    set_plant(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_the_options_menu_has_a_page_per_group(hass: HomeAssistant, entry, areas) -> None:
    await _set_up(hass, entry)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["plant", "rooms", "meter", "economy", "control", "dashboard", "all"]


async def test_only_the_page_chosen_is_shown_and_saved(hass: HomeAssistant, entry, areas) -> None:
    await _set_up(hass, entry)
    before = dict(entry.options)
    result = await _options(hass, entry, "economy")
    assert result["step_id"] == "economy"
    economy = {key: value for key, value in default_options().items() if key in result["data_schema"].schema}
    result = await hass.config_entries.options.async_configure(result["flow_id"], {**economy, CONF_HEAT_PRICE: 0.77})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.options == {**before, CONF_HEAT_PRICE: 0.77}

    result = await _options(hass, entry, "dashboard")
    assert result["step_id"] == "dashboard"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"dashboard": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.options["dashboard"] is False and entry.options[CONF_ROOMS] == before[CONF_ROOMS]


async def test_the_rooms_alone(hass: HomeAssistant, entry, areas) -> None:
    await _set_up(hass, entry)
    result = await _options(hass, entry, "rooms")
    assert _suggested(result, CONF_AREAS) == [areas["living"], areas["bath"]]
    result = await hass.config_entries.options.async_configure(result["flow_id"], {CONF_AREAS: [areas["living"]]})
    assert result["step_id"] == "room"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {ROOM_CLIMATES: ["climate.living_trv"]})
    assert result["type"] is FlowResultType.CREATE_ENTRY  # no extra heat source: nothing else to ask
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [room[ROOM_AREA] for room in entry.options[CONF_ROOMS]] == [areas["living"]]


async def test_the_plant_alone_and_with_another_heat_source(hass: HomeAssistant, entry, areas) -> None:
    await _set_up(hass, entry)
    plant = {CONF_SUPPLY: SUPPLY, CONF_RETURN: RETURN, CONF_OUTDOOR: OUTDOOR}
    hass.states.async_set("weather.home", "cloudy", {"temperature": 4.0, "temperature_unit": "°C"})
    result = await _options(hass, entry, "plant")
    result = await hass.config_entries.options.async_configure(result["flow_id"], {**plant, "weather_entity_id": "weather.home"})
    assert result["type"] is FlowResultType.CREATE_ENTRY  # the same source: saved at once
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.options["weather_entity_id"] == "weather.home"

    # another source clears its heat per unit and fuel price: the meter and economy pages ask for them again
    hass.config_entries.async_update_entry(entry, options={**entry.options, "heat_per_unit": 3.0, "fuel_price": 4.0})
    await hass.async_block_till_done(wait_background_tasks=True)
    result = await _options(hass, entry, "plant")
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"heat_source": "boiler", CONF_OUTDOOR: OUTDOOR})
    assert result["step_id"] == "meter" and "heat_per_unit" in result["data_schema"].schema
    asked = _default(result, "heat_per_unit")
    assert asked == 8.5  # a boiler's usual heat per unit, not the 3.0 of the source before
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["step_id"] == "economy" and "fuel_price" in result["data_schema"].schema
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"fuel_price": 9.0})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert (entry.options["heat_source"], entry.options["fuel_price"]) == ("boiler", 9.0)
    assert entry.options["heat_per_unit"] == asked


async def test_a_page_alone_shows_its_errors_and_then_saves(hass: HomeAssistant, entry, areas) -> None:
    await _set_up(hass, entry)
    plant = {CONF_SUPPLY: SUPPLY, CONF_RETURN: RETURN, CONF_OUTDOOR: OUTDOOR}
    result = await _options(hass, entry, "plant")
    result = await hass.config_entries.options.async_configure(result["flow_id"], {CONF_SUPPLY: SUPPLY, CONF_RETURN: RETURN})
    assert (result["step_id"], result["errors"]) == ("plant", {"base": "outdoor_required"})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**plant, CONF_CONTROL_MODE: "supply", CONF_SUPPLY_MIN: 50, CONF_SUPPLY_MAX: 40}
    )
    assert result["errors"] == {"base": "limits_reversed"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**plant, CONF_CONTROL_MODE: "supply", CONF_SUPPLY_MIN: 25, CONF_SUPPLY_MAX: 45}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY  # not on to the rooms
    await hass.async_block_till_done(wait_background_tasks=True)
    assert (entry.options[CONF_CONTROL_MODE], entry.options[CONF_SUPPLY_MAX]) == ("supply", 45)


async def test_the_boiler_cannot_be_a_rooms_heat_source(hass: HomeAssistant, entry, areas) -> None:
    """The plant page alone checks it too (else the room's page did, which came after it)."""
    rooms = [{**entry.options[CONF_ROOMS][0], "heater_entity_id": "switch.heater"}, entry.options[CONF_ROOMS][1]]
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_ROOMS: rooms})
    await _set_up(hass, entry)
    plant = {"heat_source": "boiler", CONF_OUTDOOR: OUTDOOR, CONF_CONTROL_MODE: "none"}
    result = await _options(hass, entry, "plant")
    result = await hass.config_entries.options.async_configure(result["flow_id"], {**plant, "boiler_entity_id": "switch.heater"})
    assert (result["step_id"], result["errors"]) == ("plant", {"base": "boiler_taken"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {**plant, "boiler_entity_id": "switch.boiler"})
    assert result["step_id"] == "meter"


async def test_all_pages_ask_each_page_once_with_another_heat_source(hass: HomeAssistant, entry, areas) -> None:
    await _set_up(hass, entry)
    result = await _options(hass, entry)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"heat_source": "boiler", CONF_OUTDOOR: OUTDOOR})
    shown = ["plant"]
    while result["type"] is FlowResultType.FORM:
        shown.append(result["step_id"])
        given = {"fuel_price": 9.0} if result["step_id"] == "economy" else {}
        if result["step_id"] == "rooms":
            given = {CONF_AREAS: [areas["living"]]}
        elif result["step_id"] == "room":
            given = {ROOM_CLIMATES: ["climate.living_trv"]}
        result = await hass.config_entries.options.async_configure(result["flow_id"], given)
    assert shown == ["plant", "rooms", "room", "meter", "economy", "control", "dashboard"]
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_the_meter_and_the_presence_alone(hass: HomeAssistant, entry, areas) -> None:
    await _set_up(hass, entry)
    result = await _options(hass, entry, "meter")
    assert result["step_id"] == "meter"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"meter_lag_days": 2, "target_return_temperature": 33})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert (entry.options["meter_lag_days"], entry.options["target_return_temperature"]) == (2, 33)

    result = await _options(hass, entry, "control")
    assert result["step_id"] == "control"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"presence_entity_id": ["zone.home"]})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.options["presence_entity_id"] == ["zone.home"] and entry.options["meter_lag_days"] == 2
