"""An extra heat source in the settings and on the dashboard."""
from __future__ import annotations

import re

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.template import Template

from custom_components.degree_dealer import dashboard as dd
from custom_components.degree_dealer.const import CONF_AREAS, CONF_ROOMS, ROOM_CLIMATES, ROOM_TEMPERATURES, default_options
from custom_components.degree_dealer.heat_source import REASONS

from .conftest import OUTDOOR, RETURN, SUPPLY
from .test_controller import _setup
from .test_heater_control import HEATER, SENSOR, options


async def _rooms(hass: HomeAssistant, entry, areas):  # type: ignore[no-untyped-def]
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "all"})
    plant = {"supply_temperature_entity_id": SUPPLY, "return_temperature_entity_id": RETURN, "outdoor_temperature_entity_id": OUTDOOR}
    result = await flow.async_configure(result["flow_id"], plant)
    return flow, await flow.async_configure(result["flow_id"], {CONF_AREAS: [areas["living"], areas["bath"]]})


async def test_the_settings_of_a_heat_source(hass: HomeAssistant, entry, areas) -> None:
    await _setup(hass, entry)
    flow, result = await _rooms(hass, entry, areas)
    room = {ROOM_CLIMATES: ["climate.living_trv"], ROOM_TEMPERATURES: ["sensor.living_temperature"]}
    result = await flow.async_configure(result["flow_id"], {**room, "heater_entity_id": "climate.living_trv"})
    assert result["errors"] == {"base": "heater_taken"}
    result = await flow.async_configure(result["flow_id"], {**room, "heater_entity_id": "climate.degree_dealer_living_room"})
    assert result["errors"] == {"base": "heater_taken"}
    result = await flow.async_configure(result["flow_id"], {**room, "heater_entity_id": HEATER})
    assert result["step_id"] == "heater" and result["description_placeholders"] == {"room": "Living room"}
    result = await flow.async_configure(result["flow_id"], {"heater_efficiency": 1, "heater_power": 1800})
    assert result["step_id"] == "room" and result["description_placeholders"] == {"room": "Bathroom"}
    result = await flow.async_configure(result["flow_id"], {ROOM_CLIMATES: ["climate.bath_trv"], "heater_entity_id": HEATER})
    assert result["errors"] == {"base": "heater_taken"}
    result = await flow.async_configure(result["flow_id"], {ROOM_CLIMATES: ["climate.bath_trv"]})
    result = await flow.async_configure(result["flow_id"], {"meter_lag_days": 0, "target_return_temperature": 35})
    assert result["step_id"] == "economy" and "power_price_entity_id" in result["data_schema"].schema
    economy = {key: value for key, value in default_options().items() if key in result["data_schema"].schema}
    result = await flow.async_configure(result["flow_id"], {**economy, "power_price_entity_id": "sensor.price"})
    result = await flow.async_configure(result["flow_id"], {})
    await flow.async_configure(result["flow_id"], {"dashboard": True})
    await hass.async_block_till_done(wait_background_tasks=True)
    living, bath = entry.options[CONF_ROOMS]
    assert (living["heater_entity_id"], living["heater_power"], living["heater_efficiency"]) == (HEATER, 1800, 1)
    assert "heater_entity_id" not in bath and entry.options["power_price_entity_id"] == "sensor.price"
    assert entry.options["extra_heater"] is False and hass.states.get("switch.degree_dealer_use_extra_heat_sources").state == "off"
    assert hass.states.get(SENSOR) is not None

    # taken out again: its details, its sensor and the settings' entities go too
    flow, result = await _rooms(hass, entry, areas)
    result = await flow.async_configure(result["flow_id"], room)
    result = await flow.async_configure(result["flow_id"], {ROOM_CLIMATES: ["climate.bath_trv"]})
    result = await flow.async_configure(result["flow_id"], {"meter_lag_days": 0, "target_return_temperature": 35})
    assert "power_price_entity_id" not in result["data_schema"].schema
    result = await flow.async_configure(result["flow_id"], economy)
    result = await flow.async_configure(result["flow_id"], {})
    await flow.async_configure(result["flow_id"], {"dashboard": True})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not [key for key in entry.options[CONF_ROOMS][0] if key.startswith("heater")]
    assert hass.states.get(SENSOR) is None


def _build(rooms, language: str = "en"):  # type: ignore[no-untyped-def]
    texts = dd.load_texts(language)
    sensors = {key: f"sensor.dd_{key}" for key in dd.SENSOR_KEYS} | {key: f"{platform}.dd_{key}" for platform, key in dd.SETTINGS_ENTITIES}
    return texts, dd.build_dashboard(texts, sensors, {}, rooms, "DKK")["views"]


def _markdown(view) -> str:  # type: ignore[no-untyped-def]
    return "\n".join(card.get("content", "") for section in view["sections"] for card in section["cards"])


@pytest.mark.parametrize("language", dd.LANGUAGES)
def test_the_dashboard_has_a_section_per_heat_source(language: str) -> None:
    room = {"area_id": "stue", "name": "Stue"}
    texts, (overview, settings, analysis) = _build([{**room, "heater": "sensor.stue_heater"}, room], language)
    assert "sensor.stue_heater" in _markdown(overview) and texts["easy_heater"] in _markdown(overview)
    assert not re.search(r"\[\[|<<", _markdown(overview))
    assert texts["easy_heater_settings"] in _markdown(settings) and texts["help_heater"] in _markdown(analysis)
    texts, (overview, _, analysis) = _build([room], language)
    assert texts["easy_heater"] not in _markdown(overview) and texts["help_heater"] not in _markdown(analysis)


async def test_the_table(hass: HomeAssistant, freezer) -> None:
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to("2026-01-10 11:00:00+00:00")
    _, (overview, *_) = _build([{"area_id": "stue", "name": "Stue", "heater": "sensor.h"}])
    content = next(card["content"] for section in overview["sections"] for card in section["cards"] if "sensor.h" in card.get("content", ""))
    known = {
        "price": 1.0, "limit": 0.83, "next_start": "2026-01-10T21:15:00+01:00", "next_end": "2026-01-10T22:00:00+01:00", "next_price": 0.69,
        "saved_total": 3.51, "saved_month": 3.51, "kwh_total": 10.1, "estimated": False, "battery": None, "until": None,
    }
    hass.states.async_set("sensor.h", "too_expensive", known)
    text = Template(content, hass).async_render(parse_result=False)
    assert "| **1.00 DKK** |" in text and "21:15–22:00, mean 0.69 DKK" in text and "3.51 DKK (this month: 3.51 DKK)" in text
    hass.states.async_set("sensor.h", "no_price", {**known, "price": None, "next_start": None, "estimated": True, "battery": "held", "until": "2026-01-10T13:00:00+01:00"})
    text = Template(content, hass).async_render(parse_result=False)
    assert "| **-** |" in text and "none in the known prices" in text and "(estimate)" in text and "| Wait until | 13:00 |" in text
    # a table: no empty line in it
    assert "\n\n" not in text.strip()


async def test_every_reason_has_a_text(hass: HomeAssistant, entry) -> None:
    hass.config_entries.async_update_entry(entry, options=options(entry))
    await _setup(hass, entry)
    from homeassistant.helpers.translation import async_get_translations

    for language in ("en", "da"):
        texts = await async_get_translations(hass, language, "entity", ["degree_dealer"])
        for reason in REASONS:
            assert texts[f"component.degree_dealer.entity.sensor.heater.state.{reason}"]


async def test_degree_dealers_own_entities_cannot_be_what_it_controls(hass: HomeAssistant, entry) -> None:
    await _setup(hass, entry)
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "all"})
    plant = {"supply_temperature_entity_id": SUPPLY, "return_temperature_entity_id": RETURN, "outdoor_temperature_entity_id": OUTDOOR}
    own = "number.degree_dealer_lowest_return_limit"
    assert hass.states.get(own) is not None
    result = await flow.async_configure(result["flow_id"], {**plant, "return_limit_entity_id": own})
    assert result["errors"] == {"base": "own_entity"}
    result = await flow.async_configure(result["flow_id"], {**plant, "return_limit_entity_id": "number.ecl"})
    assert result["step_id"] == "rooms"


async def test_a_new_heat_source_brings_the_price_of_power(hass: HomeAssistant, entry, areas) -> None:
    """Chosen from the menu's rooms page: the economy page follows once, for the price of power."""
    await _setup(hass, entry)
    flow = hass.config_entries.options
    room = {ROOM_CLIMATES: ["climate.living_trv"], ROOM_TEMPERATURES: ["sensor.living_temperature"], "heater_entity_id": HEATER}
    for first in (True, False):
        result = await flow.async_init(entry.entry_id)
        result = await flow.async_configure(result["flow_id"], {"next_step_id": "rooms"})
        result = await flow.async_configure(result["flow_id"], {CONF_AREAS: [areas["living"]]})
        result = await flow.async_configure(result["flow_id"], room)
        result = await flow.async_configure(result["flow_id"], {"heater_efficiency": 1, "heater_power": 1800})
        if first:
            assert result["step_id"] == "economy" and "power_price_entity_id" in result["data_schema"].schema
            economy = {key: value for key, value in default_options().items() if key in result["data_schema"].schema}
            result = await flow.async_configure(result["flow_id"], {**economy, "power_price_entity_id": "sensor.price"})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done(wait_background_tasks=True)
        assert entry.options["power_price_entity_id"] == "sensor.price"
        assert entry.options[CONF_ROOMS][0]["heater_entity_id"] == HEATER
