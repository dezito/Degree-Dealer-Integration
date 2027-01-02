"""The generated sidebar dashboard."""
from __future__ import annotations

import json
from pathlib import Path
import re

import pytest

from homeassistant.components.lovelace.const import LOVELACE_DATA
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.template import Template
from homeassistant.util import dt as dt_util

from custom_components.degree_dealer import dashboard as dd
from custom_components.degree_dealer.dashboard import (
    ADVICE,
    LANGUAGES,
    MODEL,
    NIGHTS,
    RETURN,
    ROOM,
    SETBACK,
    TEXTS_DIR,
    DegreeDealerDashboard,
    build_dashboard,
    dashboard_language,
    dashboard_url,
    load_texts,
)
from custom_components.degree_dealer.suggestions import KINDS as SUGGESTION_KINDS

from .conftest import set_climate, set_plant

SOURCE = "\n".join(path.read_text(encoding="utf-8") for path in sorted(Path(dd.__file__).parent.glob("*.py")))


def _cards(config: dict) -> list[dict]:
    return [card for view in config["views"] for section in view.get("sections", []) for card in section["cards"]]


def _headings(view: dict) -> list[str]:
    return [section["cards"][0]["heading"] for section in view["sections"] if section["cards"][0]["type"].endswith("heading-card")]


def _rows(config: dict) -> list[str]:
    return [row["entity"] for card in _cards(config) if card["type"] == "custom:degree-dealer-status-card" for row in card["entities"]]


def _charts(config: dict) -> list[dict]:
    return [card for card in _cards(config) if card["type"] == "custom:degree-dealer-chart-card"]


def _chart(config: dict, span: str) -> dict:
    return next(chart for chart in _charts(config) if chart["graph_span"] == span)


def test_every_language_has_the_same_texts_and_all_used_keys() -> None:
    english = set(json.loads((TEXTS_DIR / "en.json").read_text(encoding="utf-8"))["dashboard"])
    templates = [SETBACK, MODEL, ROOM, dd.MOULD, NIGHTS, RETURN, dd.SUGGESTIONS] + [ADVICE.replace("<<mode>>", mode) for mode in ("supply", "return")]
    used = {key for template in templates for key in re.findall(r"\[\[(\w+)\]\]", template)}
    used |= {f"reason_{reason}" for reason in dd.REASONS}
    used |= {f"suggestion_{kind}" for kind in SUGGESTION_KINDS}
    used |= set(re.findall(r'texts\["(\w+)"\]', SOURCE))
    used |= set(re.findall(r'_read_more\(texts, "(\w+)"\)', SOURCE))
    assert used <= english, used - english
    for language in LANGUAGES:
        keys = set(json.loads((TEXTS_DIR / f"{language}.json").read_text(encoding="utf-8"))["dashboard"])
        assert keys == english, language


def test_language_and_url() -> None:
    assert dashboard_language("da") == "da"
    assert dashboard_language("en-GB") == "en"
    assert dashboard_language("nb-NO") == "nb"
    assert dashboard_language("pt") == "en"
    assert dashboard_url("Degree Dealer") == "degree-dealer"
    assert dashboard_url("Summer house") == "degree-dealer-summer-house"


def test_build_dashboard_has_an_overview_and_one_section_per_room() -> None:
    texts = load_texts("da")
    sensors = {key: f"sensor.dd_{key}" for key in dd.SENSOR_KEYS}
    plant = {"supply": "sensor.supply", "return": "sensor.return", "outdoor": None, "reference": None}
    rooms = [
        {"area_id": "stue", "name": "Stue", "climate_entity_ids": ["climate.stue"], "opening_entity_ids": ["binary_sensor.stue_vindue"]},
        {"area_id": "bad", "name": "Bad", "climate_entity_ids": ["climate.bad"]},
    ]
    sensors["learn_from_history"] = "button.dd_learn_from_history"
    sensors["explore_setback"] = "switch.dd_explore_setback"
    sensors["control_thermostats"] = "switch.dd_control_thermostats"
    config = build_dashboard(texts, sensors, {**plant, "return_limit": "number.limit"}, rooms, "DKK", "supply")
    overview, settings_view, analysis = config["views"]
    assert [view["path"] for view in config["views"]] == ["overview", "settings", "analysis"]
    assert [view["title"] for view in config["views"]] == ["Oversigt", "Indstillinger", "Analyse"]
    # the overview is short and in plain words: the graph with the next 3 days (wide), the control with the status
    # in one column (the suggestions under the status), and the history
    headings = [card["heading"] for section in overview["sections"] for card in section["cards"] if card["type"].endswith("heading-card")]
    assert headings == [texts[key] for key in ("section_house", "section_outlook", "section_control", "section_status", "section_suggestions", "section_history")]
    assert [(section.get("column_span", 1), len([card for card in section["cards"] if card["type"].endswith("heading-card")])) for section in overview["sections"]] == [(2, 2), (1, 3), (1, 1)]
    plain = [card["content"] for card in _cards({"views": [overview]}) if card["type"].endswith("markdown-card") and "<details><summary>Læs mere" in card["content"]]
    easy = ("easy_chart", "easy_outlook", "easy_house", "easy_status", "easy_suggestions", "easy_history")
    assert [texts[key] in content for key, content in zip(easy, plain, strict=True)] == [True] * 6
    assert [series["entity"] for series in _chart({"views": [overview]}, "4d")["series"]] == ["sensor.dd_night_setback", "sensor.dd_indoor_temperature", "sensor.dd_setpoint", "sensor.dd_heat_demand"]
    assert {"Stue", "Bad"} <= set(_headings(analysis))
    # every detailed text is on the analysis
    shown = json.dumps(analysis, ensure_ascii=False)
    for key in texts:
        if key.startswith("help_") and key not in ("help_week", "help_messages", "help_heater"):
            assert json.dumps(texts[key], ensure_ascii=False)[1:-1] in shown, key
    # only Degree Dealer's own cards
    assert {card["type"] for card in _cards(config)} == {f"custom:degree-dealer-{kind}-card" for kind in ("heading", "markdown", "status", "chart", "weekly-plan")}
    entities = _rows(config)
    assert "sensor.dd_supply_advice" in entities and "binary_sensor.stue_vindue" in entities
    assert "sensor.dd_return_limit_advice" not in entities
    assert {"button.dd_learn_from_history", "switch.dd_explore_setback"} <= set(entities)
    # Degree Dealer's own rows are named without the device, the plant's and the rooms' keep their names
    own = next(card for card in _cards(config) if card["type"].endswith("status-card") and card["insights"])
    assert own["entities"][0] == {"entity": "sensor.dd_indoor_temperature", "name": {"type": "entity"}}
    assert {"entity": "sensor.supply"} in next(card for card in _cards(config) if {"entity": "sensor.supply"} in card.get("entities", []))["entities"]
    # the house's last 4 days: the nights, outdoor (not configured, so left out), indoor, mean setpoint, supply, return, advice, demand
    house = _chart({"views": config["views"][-1:]}, "4d")
    assert [series["entity"] for series in house["series"]] == [
        "sensor.dd_night_setback", "sensor.dd_indoor_temperature", "sensor.dd_setpoint", "sensor.supply", "sensor.return", "sensor.dd_supply_advice", "sensor.dd_heat_demand"
    ]
    assert "nights" in house["series"][0]["data_generator"] and house["series"][0]["yaxis_id"] == "percent"
    # the heat per day of the model check: measured columns and the predicted line
    energy = next(chart for chart in _charts(config) if chart["series"][0]["entity"] == "sensor.dd_heat_loss_coefficient")
    assert energy["span"] == {"end": "day", "trim_to": True}
    assert [(series["type"], series["entity"]) for series in energy["series"]] == [("column", "sensor.dd_heat_loss_coefficient"), ("line", "sensor.dd_heat_loss_coefficient")]
    assert "d.measured" in energy["series"][0]["data_generator"] and "d.predicted" in energy["series"][1]["data_generator"]
    # a room's last 3 days: no temperature sensor, so the thermostat's temperature, and its setpoint
    room = _chart(config, "72h")
    assert [series["entity"] for series in room["series"]] == ["climate.stue", "climate.stue"]
    # a thermostat attribute's history comes from the compressed history (the series' own history is the state only)
    assert ["(p.a || {}).current_temperature" in series["data_generator"] for series in room["series"]] == [True, False]
    assert "(p.a || {}).temperature" in room["series"][1]["data_generator"] and "history" not in room["series"][1]
    # every series is named and has its unit; the entity series draw their recorded history
    for chart in _charts(config):
        assert all(series["name"] and "unit" in series for series in chart["series"])
        assert all(series.get("history") is True for series in chart["series"] if "data_generator" not in series)
    assert [series["unit"] for series in house["series"]] == ["", " °C", " °C", " °C", " °C", " °C", " %"]
    # the nights table and the year's return
    assert any("state_attr(e, 'nights')" in card.get("content", "") for card in _cards(config))
    assert any("annual_return" in card.get("content", "") for card in _cards(config))
    # no debug tab without the switch
    assert len(config["views"]) == 3
    text = json.dumps(config, ensure_ascii=False)
    # no text is left that nothing shows
    unused = {key for key in texts if key.startswith(("help_", "easy_", "section_", "group_", "view_")) and f'"{key}"' not in SOURCE and not key.startswith("view_")}
    assert unused == set()
    # every text and value filled in (the graphs' JavaScript has its own [[ ]])
    assert not re.search(r"\[\[\w+\]\]", text) and "<<" not in text
    assert "'stue'" in text and "Læs mere" in text and "DKK" in text and "Sænk fremløbet" in text


def test_dashboard_for_return_limit_and_without_control() -> None:
    texts = load_texts("en")
    sensors = {key: f"sensor.dd_{key}" for key in dd.SENSOR_KEYS}
    plant = {"supply": "sensor.supply", "return": "sensor.return", "outdoor": None, "reference": None, "return_limit": "number.limit"}
    config = build_dashboard(texts, sensors, plant, [], "DKK", "return")
    house = _chart({"views": config["views"][-1:]}, "4d")
    assert [series["entity"] for series in house["series"]][3:6] == ["sensor.supply", "sensor.return", "sensor.dd_return_limit_advice"]
    assert house["series"][6]["entity"] == "number.limit" and house["series"][6]["curve"] == "stepline"
    assert "Lower the return limit" in json.dumps(config)
    config = build_dashboard(texts, sensors, plant, [], "DKK", "none")
    text = json.dumps(config)
    assert "dd_supply_advice" not in text and "dd_return_limit_advice" not in text and "[[advice]]" not in text


async def test_dashboard_is_added_to_the_sidebar_and_editable(hass: HomeAssistant, entry) -> None:
    set_plant(hass)
    set_climate(hass, "climate.living_trv", 20.0, 21.0, "heating")
    hass.states.async_set("sensor.living_heating_power", "40", {"unit_of_measurement": "%"})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    dashboard = hass.data[LOVELACE_DATA].dashboards["degree-dealer"]
    assert isinstance(dashboard, DegreeDealerDashboard)
    config = await dashboard.async_load(False)
    overview, settings_view, analysis = config["views"]
    assert {"Living room", "Bathroom"} <= set(_headings(analysis))
    # every option is on the settings page exactly once, in groups with a plain explanation
    english = load_texts("en")
    rows = _rows({"views": [settings_view]})
    assert len(rows) == len(set(rows))
    for group in ("group_times", "group_control", "section_rooms", "group_money", "group_advanced"):
        assert english[group] in _headings(settings_view)
    registry = er.async_get(hass)
    options = {registry.async_get_entity_id(platform, "degree_dealer", f"{entry.entry_id}_{key}") for platform, key in dd.SETTINGS_ENTITIES}
    assert options - {None} <= set(rows) and len(options) > 25
    for section in settings_view["sections"]:
        if section["cards"][0]["heading"] not in ("Living room", "Bathroom") and len(section["cards"]) > 1:
            assert section["cards"][1]["content"].startswith("<details>")

    # the markdown templates render in Home Assistant
    for template in (ADVICE, SETBACK, MODEL, ROOM):
        content = dd._fill(
            template,
            load_texts("en"),
            advice="sensor.degree_dealer_recommended_return_limit",
            mode="return",
            learning="sensor.degree_dealer_days_learnt",
            setback="sensor.degree_dealer_night_setback",
            heat_loss="sensor.degree_dealer_heat_loss_coefficient",
            indoor="sensor.degree_dealer_indoor_temperature",
            currency="DKK",
            area=next(iter(entry.options["rooms"]))["area_id"],
        )
        rendered = Template(content, hass).async_render(parse_result=False)
        assert "Traceback" not in rendered
    room_text = dd._fill(ROOM, load_texts("en"), indoor="sensor.degree_dealer_indoor_temperature", area=entry.options["rooms"][0]["area_id"])
    assert "40.0 %" in Template(room_text, hass).async_render(parse_result=False)

    # a test night with a recorded last night
    hass.states.async_set(
        "sensor.test_setback",
        "2.0",
        {
            "mode": "test",
            "preview_mode": None,
            "window_start": "2026-01-10T21:00:00+01:00",
            "window_end": "2026-01-11T07:00:00+01:00",
            "comfort_temperature": 22.0,
            "outdoor_temperature": 1.0,
            "recovery_start": "2026-01-11T04:30:00+01:00",
            "model_best": 0.0,
            "exploring": True,
            "test_nights": {"1": 3, "2": 1, "3": 0},
            "test_nights_wanted": 3,
            "return_rise": 4.0,
            "return_rise_learnt": False,
            "last_night": {"date": "2026-01-09", "depth": 1.0, "lowest": 21.1, "comfort_reached": False, "return_rise": 3.5, "valid": True},
            "options": [],
            "missing": [],
        },
    )
    setback_text = dd._fill(SETBACK, load_texts("en"), setback="sensor.test_setback", currency="DKK")
    rendered = Template(setback_text, hass).async_render(parse_result=False)
    for expected in ("Test setback tonight: 2.0 K", "Trying a depth", "1 K: 3/3, 2 K: 1/3, 3 K: 0/3", "cold morning", "3.5 K"):
        assert expected in rendered, expected
    # warm again: only shown when the night heats up after its end (no preheat)
    assert "| Warm again |" not in rendered
    after = {**hass.states.get("sensor.test_setback").attributes, "recovery_start": "2026-01-11T07:00:00+01:00", "heat_after": True, "warm_at": "2026-01-11T09:30:00+01:00"}
    hass.states.async_set("sensor.test_setback", "2.0", after)
    rendered = Template(setback_text, hass).async_render(parse_result=False)
    warm = dt_util.as_local(dt_util.parse_datetime("2026-01-11T09:30:00+01:00")).strftime("%H:%M")
    assert f"| Warm again | {warm} |" in rendered
    preview = {
        **hass.states.get("sensor.test_setback").attributes,
        "mode": "preview",
        "preview_mode": "test",
        "last_night": None,
    }
    hass.states.async_set("sensor.test_setback", "1.0", preview)
    rendered = Template(setback_text, hass).async_render(parse_result=False)
    assert "Test setback tonight: 1.0 K" in rendered and "(Trying a depth)" in rendered
    texts = load_texts("en")
    # trying setbacks while the model still learns: the test depth and what is missing
    hass.states.async_set("sensor.test_setback", "1.0", {**preview, "missing": ["time_constant"]})
    rendered = Template(setback_text, hass).async_render(parse_result=False)
    assert "Test setback tonight: 1.0 K" in rendered and texts["missing_tau"] in rendered
    # a night without a fixed setback
    hass.states.async_set("sensor.test_setback", "unknown", {**preview, "mode": None, "preview_mode": None})
    rendered = Template(setback_text, hass).async_render(parse_result=False)
    assert texts["setback_no_plan"] in rendered and texts["mode_preview"] not in rendered
    # unknown while the model learns (exploring off): what is missing, not "no plan"
    hass.states.async_set("sensor.test_setback", "unknown", {**preview, "mode": None, "preview_mode": None, "missing": ["time_constant"]})
    rendered = Template(setback_text, hass).async_render(parse_result=False)
    assert texts["setback_no_plan"] not in rendered and texts["missing_tau"] in rendered
    # unavailable, without attributes: renders, without claiming there is no plan
    hass.states.async_set("sensor.test_setback", "unavailable", {})
    rendered = Template(setback_text, hass).async_render(parse_result=False)
    assert texts["setback_no_plan"] not in rendered
    # the model's pick: not worth it
    hass.states.async_set("sensor.test_setback", "0.0", {**preview, "mode": "advice", "preview_mode": None})
    rendered = Template(setback_text, hass).async_render(parse_result=False)
    assert texts["setback_not_worth_it"] in rendered and texts["mode_advice"] in rendered

    await dashboard.async_save({"views": [{"title": "Mine"}]})
    assert (await dashboard.async_load(False))["views"][0]["title"] == "Mine"
    await dashboard.async_delete()
    assert (await dashboard.async_load(False))["views"][0]["path"] == "overview"

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert "degree-dealer" not in hass.data[LOVELACE_DATA].dashboards


def test_a_house_with_few_entities_gets_the_texts_of_what_it_has() -> None:
    texts = load_texts("en")
    config = build_dashboard(texts, {"indoor_temperature": "sensor.indoor"}, {}, [{"area_id": "loft", "name": "Loft", "settings": ["switch.loft_exclude"]}], "DKK", "none")
    text = json.dumps(config, ensure_ascii=False)
    assert texts["easy_room_advice"] in text and texts["easy_room"] not in text
    assert texts["section_history"] not in _headings(config["views"][0]) and texts["group_economy"] not in _headings(config["views"][-1])


async def test_no_dashboard_when_turned_off(hass: HomeAssistant, entry) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "dashboard": False})
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert "degree-dealer" not in hass.data[LOVELACE_DATA].dashboards
    # nor a button to reset it
    assert er.async_get(hass).async_get_entity_id("button", "degree_dealer", f"{entry.entry_id}_reset_dashboard") is None


async def test_the_reset_button_drops_the_edits(hass: HomeAssistant, entry, hass_admin_user) -> None:
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    button = er.async_get(hass).async_get_entity_id("button", "degree_dealer", f"{entry.entry_id}_reset_dashboard")
    assert button is not None
    assert er.async_get(hass).async_get(button).entity_category == "diagnostic"
    dashboard = hass.data[LOVELACE_DATA].dashboards["degree-dealer"]
    # it is on the settings page
    settings_view = (await dashboard.async_load(False))["views"][1]
    assert button in _rows({"views": [settings_view]})
    await dashboard.async_save({"views": [{"title": "Mine"}]})
    # not for a user who is not an administrator: the edits stay
    user = await hass.auth.async_create_user("Test user", group_ids=["system-users"])
    with pytest.raises(Unauthorized):
        await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True, context=Context(user_id=user.id))
    assert dashboard.customized
    await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True, context=Context(user_id=hass_admin_user.id))
    assert not dashboard.customized
    assert (await dashboard.async_load(False))["views"][0]["path"] == "overview"
    # without a saved copy it does nothing
    await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
    assert not dashboard.customized
    # the dashboard turned off: the button goes too
    hass.config_entries.async_update_entry(entry, options={**entry.options, "dashboard": False})
    await hass.async_block_till_done()
    assert er.async_get(hass).async_get_entity_id("button", "degree_dealer", f"{entry.entry_id}_reset_dashboard") is None


def test_room_graph_uses_the_sensors_and_shows_every_setpoint_and_valve() -> None:
    texts = load_texts("en")
    room = {
        "area_id": "stue",
        "name": "Stue",
        "climate_entity_ids": ["climate.stue", "climate.kokken"],
        "temperature_entity_ids": ["sensor.stue_temperature"],
        "valve_entity_ids": ["sensor.stue_valve"],
    }
    config = build_dashboard(texts, {}, {}, [room], "DKK")
    chart = _chart(config, "72h")
    # the room's temperature is the sensor's (as Degree Dealer reads it), the thermostats only give their setpoints
    assert [(series["entity"], series.get("attribute"), series.get("name")) for series in chart["series"]] == [
        ("sensor.stue_temperature", None, "Temperature"),
        ("climate.stue", None, "Setpoint 1"),
        ("climate.kokken", None, "Setpoint 2"),
        ("sensor.stue_valve", None, "Valve demand"),
    ]
    # in °F, as Home Assistant gives the states and attributes
    config = build_dashboard(texts, {}, {}, [room], "DKK", temperature_unit="°F")
    assert [series["unit"] for series in _chart(config, "72h")["series"]] == [" °F", " °F", " °F", " %"]
    # the humidity sensors on the percent axis
    config = build_dashboard(texts, {}, {}, [{**room, "humidity_entity_ids": ["sensor.stue_humidity"]}], "DKK")
    humidity = _chart(config, "72h")["series"][-1]
    assert (humidity["entity"], humidity["yaxis_id"], humidity["name"]) == ("sensor.stue_humidity", "percent", "Humidity")
    assert [axis["id"] for axis in chart["yaxis"]] == ["temperature", "percent"]
    # a room without any entity has no graph; without sensors or valves the overview has no house graph
    config = build_dashboard(texts, {}, {}, [{"area_id": "loft", "name": "Loft"}], "DKK")
    assert _charts(config) == []


def test_debug_tab_only_with_the_switch() -> None:
    config = build_dashboard(load_texts("en"), {}, {}, [], "DKK", "none", debug=True)
    assert config["views"][-1]["strategy"] == {"type": "custom:degree-dealer-effects"}


async def test_nights_table_and_the_years_return_render(hass: HomeAssistant) -> None:
    texts = load_texts("en")
    nights = [
        {"date": "2026-01-10", "start": "2026-01-10T22:00:00+01:00", "end": "2026-01-11T06:00:00+01:00", "depth": 2.0, "lowest": 20.1,
         "comfort_reached": True, "comfort_at": "2026-01-11T05:40:00+01:00", "return_rise": 3.5, "valid": True},
        {"date": "2026-01-09", "start": "2026-01-09T22:00:00+01:00", "end": "2026-01-10T06:00:00+01:00", "depth": 1.0, "lowest": None,
         "comfort_reached": False, "comfort_at": None, "return_rise": None, "valid": False},
        {"date": "2026-01-08", "start": "2026-01-08T22:00:00+01:00", "end": "2026-01-09T06:00:00+01:00", "depth": 0.0, "lowest": 21.5,
         "comfort_reached": None, "comfort_at": None, "return_rise": None, "valid": True},
    ]
    hass.states.async_set("sensor.setback", "1.0", {"unit_of_measurement": "K", "nights": nights})
    content = dd._fill(NIGHTS, texts, setback="sensor.setback")
    rendered = Template(content, hass).async_render(parse_result=False)
    lines = [line for line in rendered.splitlines() if line.startswith("| 2026")]
    assert lines[1] == "| 2026-01-09 | 1.0 K | - | cold morning | - | No |"
    assert lines[2] == "| 2026-01-08 | 0.0 K | 21.5 °C | - | - | Yes |"
    assert lines[0].startswith("| 2026-01-10 | 2.0 K | 20.1 °C | ") and lines[0].endswith(" | 3.5 K | Yes |")
    # in °F: the setback in °F degrees, the temperatures in °F
    hass.states.async_set("sensor.setback", "1.8", {"unit_of_measurement": "°F", "nights": nights[:1]})
    rendered = Template(content, hass).async_render(parse_result=False)
    assert "| 3.6 °F | 68.2 °F |" in rendered and "| 6.3 °F | Yes |" in rendered
    # no nights yet
    hass.states.async_set("sensor.setback", "unknown", {})
    assert texts["nights_none"] in Template(content, hass).async_render(parse_result=False)

    hass.states.async_set("sensor.excess", "-2.0", {"unit_of_measurement": "K", "annual_return": 33.0, "penalty_temperature": 35.0, "year_kwh": 4200})
    content = dd._fill(RETURN, texts, return_excess="sensor.excess")
    rendered = Template(content, hass).async_render(parse_result=False)
    assert "| This year's return | 33.0 °C |" in rendered and "35.0 °C (2.0 K below)" in rendered and "| Heat this year | 4200 kWh |" in rendered
    hass.states.async_set("sensor.excess", "1.0", {"unit_of_measurement": "°F", "annual_return": 36.0, "penalty_temperature": 35.0, "year_kwh": None})
    rendered = Template(content, hass).async_render(parse_result=False)
    assert "96.8 °F" in rendered and "(1.8 °F above)" in rendered and "| Heat this year | - kWh |" in rendered
    # without a usable tariff
    hass.states.async_set("sensor.excess", "1.0", {"unit_of_measurement": "K", "annual_return": None, "penalty_temperature": None, "year_kwh": None})
    rendered = Template(content, hass).async_render(parse_result=False)
    assert "| This year's return | - |" in rendered and "below" not in rendered and "above" not in rendered


async def test_a_copy_saved_with_the_old_cards_raises_the_repair_until_reset(hass: HomeAssistant, entry, hass_storage) -> None:
    from homeassistant.helpers import issue_registry as ir

    from custom_components.degree_dealer.dashboard_repair import saved_copy_issue

    hass_storage[f"degree_dealer.{entry.entry_id}.dashboard_custom"] = {
        "version": 1,
        "key": f"degree_dealer.{entry.entry_id}.dashboard_custom",
        "data": {"config": {"views": [{"sections": [{"type": "grid", "cards": [{"type": "tile", "entity": "sensor.x"}]}]}]}},
    }
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    issues = ir.async_get(hass)
    assert issues.async_get_issue("degree_dealer", saved_copy_issue(entry.entry_id)) is not None
    dashboard = hass.data[LOVELACE_DATA].dashboards["degree-dealer"]
    # saving a copy with the new cards clears it, an old one raises it again, a reset clears it
    await dashboard.async_save({"views": [{"cards": [{"type": "custom:degree-dealer-status-card", "entities": []}]}]})
    assert issues.async_get_issue("degree_dealer", saved_copy_issue(entry.entry_id)) is None
    await dashboard.async_save({"views": [{"cards": [{"type": "history-graph", "entities": []}]}]})
    assert issues.async_get_issue("degree_dealer", saved_copy_issue(entry.entry_id)) is not None
    await dashboard.async_delete()
    assert issues.async_get_issue("degree_dealer", saved_copy_issue(entry.entry_id)) is None


def test_the_js_smoke_test_renders_the_dashboards_charts() -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("gen_cards", Path(__file__).parent / "frontend" / "gen_cards.py")
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    assert gen.CARDS.read_text(encoding="utf-8") == gen.text(), "run: python tests/frontend/gen_cards.py"
    # the smoke test's made-up history must also be in Home Assistant's compressed format
    assert "a: { current_temperature" in (Path(__file__).parent / "frontend" / "smoke_test.js").read_text(encoding="utf-8")


def test_insights_only_on_the_status_card_and_the_new_charts() -> None:
    texts = load_texts("en")
    sensors = {key: f"sensor.dd_{key}" for key in dd.SENSOR_KEYS}
    config = build_dashboard(texts, sensors, {"supply": "sensor.supply", "weather": "weather.home"}, [], "DKK", "supply", temperature_unit="°F")
    statuses = [card for card in _cards(config) if card["type"].endswith("status-card")]
    # the tiles for tonight and the advice only on the two status sections' cards, which have both sensors as rows
    tiles = [card for card in statuses if card["insights"]]
    assert len(tiles) == 2
    for card in tiles:
        assert {"sensor.dd_night_setback", "sensor.dd_supply_advice"} <= {row["entity"] for row in card["entities"]}
    assert {"entity": "sensor.dd_night_setback", "name": {"type": "entity"}} in statuses[0]["entities"]
    # without an outdoor sensor the weather entity's temperature, from its attribute history (cached)
    outdoor = _chart(config, "4d")["series"][1]
    assert outdoor["entity"] == "weather.home" and "(p.a || {}).temperature" in outdoor["data_generator"]
    assert "__degreeDealerHistory" in outdoor["data_generator"] and "300000" in outdoor["data_generator"]
    # last night and tonight: measured indoor, the two predicted curves in °F
    night = _chart(config, "48h")
    assert night["span"] == {"end": "day", "offset": "+8h"}
    assert [series.get("data_generator", "").count(key) > 0 for series, key in zip(night["series"][2:], ("last_night_curve", "plan_curve"))] == [True, True]
    assert "const F = true" in night["series"][3]["data_generator"]
    # the return by month: year to date, each month and the penalty temperature
    months = _chart(config, "730d")
    assert ["m.year_return" in months["series"][0]["data_generator"], "m.return" in months["series"][1]["data_generator"]] == [True, True]
    assert "'penalty_temperature' === 'penalty_temperature'" in months["series"][2]["data_generator"]
    # without the setback sensor no night chart
    config = build_dashboard(texts, {**sensors, "night_setback": None}, {}, [], "DKK", "none")
    assert all(chart["graph_span"] != "48h" for chart in _charts(config))


async def test_the_years_cost_and_aconto_render(hass: HomeAssistant) -> None:
    texts = load_texts("en")
    content = dd._fill(RETURN, texts, return_excess="sensor.excess", currency="DKK")
    base = {"unit_of_measurement": "K", "annual_return": 33.0, "penalty_temperature": 35.0, "year_kwh": 4200}
    hass.states.async_set("sensor.excess", "-2.0", {**base, "year_heat_cost": 3150.0, "year_tariff_cost": -84.0, "year_projected_kwh": 11800, "year_projected_cost": 9500.0,
                                                    "aconto_paid": 9000.0, "aconto_year": 9600.0, "settlement": 100.0})
    rendered = Template(content, hass).async_render(parse_result=False)
    for expected in ("| Heat this year, cost | 3150.00 DKK |", "| Return tariff this year | 84.00 DKK (bonus) |", "| Whole year (expected) | 11800 kWh, 9500.00 DKK |",
                     "| Aconto paid | 9000.00 DKK (of 9600.00 DKK) |", "| Expected settlement | 100.00 DKK back |"):
        assert expected in rendered, expected
    hass.states.async_set("sensor.excess", "-2.0", {**base, "year_heat_cost": 3150.0, "year_tariff_cost": 12.5, "year_projected_kwh": None, "year_projected_cost": None,
                                                    "aconto_paid": 9000.0, "aconto_year": 9600.0, "settlement": None})
    rendered = Template(content, hass).async_render(parse_result=False)
    assert "| Return tariff this year | 12.50 DKK |" in rendered and "| Whole year (expected) | - |" in rendered and "| Expected settlement | - |" in rendered
    # a settlement to pay
    hass.states.async_set("sensor.excess", "-2.0", {**base, "aconto_paid": 900.0, "aconto_year": 3600.0, "settlement": -29610.31})
    assert "| Expected settlement | 29610.31 DKK to pay |" in Template(content, hass).async_render(parse_result=False)
    # without an aconto no aconto rows; without a tariff no tariff cost
    hass.states.async_set("sensor.excess", "-2.0", {**base, "year_heat_cost": None, "year_tariff_cost": None, "aconto_paid": None})
    rendered = Template(content, hass).async_render(parse_result=False)
    assert "| Return tariff this year | - |" in rendered and "| Heat this year, cost | - |" in rendered and "Aconto" not in rendered and "settlement" not in rendered


@pytest.mark.parametrize("language", LANGUAGES)
async def test_the_next_days_render(hass: HomeAssistant, freezer, language: str) -> None:
    """A row per stretch, a preliminary night, the notes; the time as the house's clock shows it."""
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    texts = load_texts(language)
    content = next(
        card["content"]
        for card in _cards({"views": [build_dashboard(texts, {"weekly_plan": "sensor.plan"}, {}, [], "DKK")["views"][0]]})
        if "next_days" in card.get("content", "")
    )
    assert not re.search(r"\[\[\w+\]\]|<<\w+>>", content)
    rows = [
        {"start": "2027-01-04T12:00:00+01:00", "end": "2027-01-04T22:00:00+01:00", "temperature": 21.0, "reason": "day", "fixed": True},
        {"start": "2027-01-04T22:00:00+01:00", "end": "2027-01-05T04:30:00+01:00", "temperature": 19.0, "reason": "night", "fixed": False},
        {"start": "2027-01-05T04:30:00+01:00", "end": "2027-01-05T12:00:00+01:00", "temperature": 21.0, "reason": "recovery", "fixed": False},
        # three days ahead: the days after tomorrow by their weekday (Wednesday 6 and Thursday 7 January)
        {"start": "2027-01-05T12:00:00+01:00", "end": "2027-01-06T07:00:00+01:00", "temperature": 21.0, "reason": "night_unplanned", "fixed": True},
        {"start": "2027-01-06T07:00:00+01:00", "end": "2027-01-07T00:00:00+01:00", "temperature": 21.0, "reason": "day", "fixed": True},
    ]
    freezer.move_to("2027-01-04 11:00:00+00:00")
    hass.states.async_set("sensor.plan", "day", {"next_days": rows, "nobody_home": True, "applied": False})
    text = Template(content, hass).async_render(parse_result=False)
    lines = text.strip().split("\n")
    assert lines[2] == f"| 12:00–22:00 | **21.0 °C** | {texts['plan_day']} |"
    assert lines[3] == f"| 22:00–{texts['outlook_tomorrow']} 04:30 | **19.0 °C** | {texts['plan_night']} ({texts['outlook_preview']}) |"
    assert lines[4].startswith(f"| {texts['outlook_tomorrow']} 04:30–12:00 |") and texts["plan_recovery"] in lines[4]
    days = texts["outlook_days"].split(",")
    assert len(days) == 7
    assert lines[5].startswith(f"| {texts['outlook_tomorrow']} 12:00–{days[2]} 07:00 |")
    assert lines[6].startswith(f"| {days[2]} 07:00–{days[3]} 00:00 |")
    assert texts["outlook_nobody_home"] in text and texts["outlook_not_applied"] in text
    assert "\n\n" + texts["outlook_nobody_home"] in text  # not a row of the table
    # just after midnight a stretch from before it is not tomorrow's
    freezer.move_to("2027-01-04 23:02:00+00:00")
    text = Template(content, hass).async_render(parse_result=False)
    assert "| 22:00–04:30 | **19.0 °C** |" in text and f"| {texts['outlook_tomorrow']} 04:30" not in text
    hass.states.async_set("sensor.plan", "day", {"next_days": [], "applied": True})
    assert Template(content, hass).async_render(parse_result=False).strip() == texts["outlook_none"]
    # every reason the plan can give has its text
    for reason in dd.OUTLOOK_REASONS:
        assert texts[f"plan_{reason}"]


def test_the_house_charts_show_the_mean_setpoint_next_to_the_indoor_temperature() -> None:
    texts = dd.load_texts("da")
    sensors = {key: f"sensor.dd_{key}" for key in dd.SENSOR_KEYS}
    chart = dd._house_chart(texts, sensors, {"outdoor": "sensor.outdoor"}, None, None, "", "°C")
    entities = [series["entity"] for series in chart["series"]]
    setpoint = chart["series"][entities.index("sensor.dd_setpoint")]
    assert entities.index("sensor.dd_setpoint") == entities.index("sensor.dd_indoor_temperature") + 1
    assert setpoint["name"] == "Setpunkt (snit)" and setpoint["history"] is True and setpoint["unit"] == " °C"
    assert setpoint["yaxis_id"] == "temperature" and setpoint["curve"] == "stepline"
    # both read-more texts name it
    assert "setpunkt" in texts["easy_chart"] and "setpunkt" in texts["help_supply_return"]
    # without the sensor the chart is as before
    chart = dd._house_chart(texts, {**sensors, "setpoint": None}, {"outdoor": "sensor.outdoor"}, None, None, "", "°C")
    assert "sensor.dd_setpoint" not in [series["entity"] for series in chart["series"]]
    # nor without the indoor temperature it is drawn next to
    chart = dd._house_chart(texts, {**sensors, "indoor_temperature": None}, {"outdoor": "sensor.outdoor"}, None, None, "", "°C")
    assert "sensor.dd_setpoint" not in [series["entity"] for series in chart["series"]]
