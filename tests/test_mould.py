"""Mould risk at the coldest surface of a room, and the night setback kept above it."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers.template import Template

from custom_components.degree_dealer import dashboard as dd
from custom_components.degree_dealer.dashboard import ROOM, SETBACK, load_texts
from custom_components.degree_dealer.learning import RoomLearner
from custom_components.degree_dealer.mould import (
    dew_point,
    min_room_temperature,
    night_min_temperature,
    risk_level,
    room_mould,
    saturation_pressure,
    surface_humidity,
    surface_temperature,
    vapour_pressure,
)

from .conftest import OUTDOOR, set_climate
from .test_night_plan import _at, _refresh, _setup, _switch

NOW = datetime(2026, 1, 10, 12, tzinfo=UTC)


def test_the_coldest_surface_at_the_building_code_design_point() -> None:
    # tables: 2339 Pa at 20 °C, the formula within 0.4 %
    assert saturation_pressure(20.0) == pytest.approx(2339, rel=0.004)
    assert dew_point(saturation_pressure(12.5)) == pytest.approx(12.5)
    # DIN 4108-2 picks f_Rsi 0.7 so that 20 °C and 50 % at -5 °C outdoor give about 80 % in the corner
    # (12.5 °C; DIN's own limit is 12.6 °C)
    assert surface_temperature(20.0, -5.0) == pytest.approx(12.5)
    assert surface_humidity(20.0, vapour_pressure(20.0, 50.0), -5.0) == pytest.approx(80.0, abs=1.0)
    # a corner colder than the dew point: water on the wall, at most 100 %
    assert surface_humidity(20.0, vapour_pressure(20.0, 90.0), -10.0) == 100.0


def test_the_lowest_room_temperature_without_mould() -> None:
    # 21 °C and 45 % (1119 Pa) at 0 °C outdoor: the corner must stay above 11.97 °C, the room above 17.1 °C
    vapour = vapour_pressure(21.0, 45.0)
    assert min_room_temperature(vapour, 0.0) == pytest.approx(17.1, abs=0.1)
    # at that temperature the corner is at the limit, with the same water in the air
    assert surface_humidity(min_room_temperature(vapour, 0.0), vapour, 0.0) == pytest.approx(80.0)
    # colder outdoors, warmer rooms; a better corner (factor 0.8) needs less
    assert min_room_temperature(vapour, -10.0) > min_room_temperature(vapour, 0.0)
    assert min_room_temperature(vapour, -10.0, factor=0.8) < min_room_temperature(vapour, -10.0)


def test_the_night_is_judged_with_the_day_mean() -> None:
    # 21 °C and 50 % (1241 Pa) at 0 °C: the corner is at 74.3 % by day, so a 10 h night may reach
    # (80 × 24 - 74.3 × 14) / 10 = 87.9 %: a corner of 12.1 °C, a room of 17.3 °C
    vapour = vapour_pressure(21.0, 50.0)
    assert night_min_temperature(vapour, 21.0, 0.0, 10.0) == pytest.approx(17.3, abs=0.1)
    # at -5 °C the corner is over 80 % already by day (81.9 %): no night below the day's temperature
    assert night_min_temperature(vapour, 21.0, -5.0, 10.0) > 21.0
    # a dry room may go as low as 90 % in the night, not lower
    dry = vapour_pressure(21.0, 30.0)
    # 745 Pa: 90 % at a corner of 4.3 °C, the room at 6.1 °C at 0 °C outdoors (far below any setting)
    assert night_min_temperature(dry, 21.0, 0.0, 10.0) == pytest.approx(6.08, abs=0.01)
    assert surface_humidity(night_min_temperature(dry, 21.0, 0.0, 10.0), dry, 0.0) == pytest.approx(90.0)
    # a longer night leaves less to spare
    assert night_min_temperature(vapour, 21.0, 0.0, 14.0) > night_min_temperature(vapour, 21.0, 0.0, 10.0)


def test_risk_levels_and_a_room_now_and_over_the_day() -> None:
    assert [risk_level(value) for value in (None, 69.9, 70.0, 79.9, 80.0)] == [None, "ok", "elevated", "elevated", "high"]
    mean = (vapour_pressure(21.0, 45.0), 21.0, 0.0)
    room = room_mould(21.0, 70.0, 0.0, False, mean)
    # the shower now does not change the day's risk: 1117 Pa at a 14.7 °C corner (1669 Pa) is 66.9 %
    assert (room.surface_mean, room.level) == (66.9, "ok")
    assert room.surface_now > 90
    assert room.vapour == mean[0]
    # without a day's mean: the risk is not known, the air now is used for the night
    room = room_mould(21.0, 45.0, 0.0, False, None)
    assert (room.surface_mean, room.level) == (None, None)
    assert room.vapour == pytest.approx(vapour_pressure(21.0, 45.0))
    # a window open: the air is the outdoor air's; a sensor reading 0 % is a fault
    assert room_mould(21.0, 45.0, 0.0, True, None).vapour is None
    assert room_mould(21.0, 0.0, 0.0, False, None).vapour is None
    assert room_mould(21.0, 45.0, 0.0, True, mean).vapour == mean[0]
    # a mean older than two hours is no risk now, but the night is still judged with it
    room = room_mould(21.0, 45.0, 0.0, True, None, older_mean=mean)
    assert (room.level, room.vapour, room.day_temperature, room.day_outdoor) == (None, mean[0], 21.0, 0.0)
    # without an outdoor temperature the corners are not known, the room's water is
    room = room_mould(21.0, 45.0, None, False, None)
    assert (room.surface_now, room.vapour) == (None, pytest.approx(vapour_pressure(21.0, 45.0)))


def test_the_room_learns_a_day_mean_of_its_humidity() -> None:
    room = RoomLearner()
    room.update_humidity(NOW, 21.0, 45.0, 0.0)
    assert room.humidity_mean(NOW) is None  # not six hours yet
    for step in range(1, 73):  # six hours at 5 minutes
        room.update_humidity(NOW + timedelta(minutes=5 * step), 21.0, 45.0, 0.0)
    later = NOW + timedelta(hours=6)
    assert room.humidity_mean(later) == pytest.approx((vapour_pressure(21.0, 45.0), 21.0, 0.0))
    # an hour of a shower at 95 % moves the day's mean a little: 1/24 of the way per hour
    before = room.vapour_pressure
    for step in range(1, 13):
        room.update_humidity(later + timedelta(minutes=5 * step), 21.0, 95.0, 0.0)
    shower = vapour_pressure(21.0, 95.0)
    assert room.vapour_pressure == pytest.approx(before + (shower - before) * (1 - (1 - 1 / 288) ** 12))
    # a window open is outdoor air: not learnt; a missing or broken sensor neither
    at = room.humidity_at
    room.update_humidity(later + timedelta(hours=1, minutes=5), 21.0, 30.0, 0.0, paused=True)
    room.update_humidity(later + timedelta(hours=1, minutes=5), 21.0, None, 0.0)
    room.update_humidity(later + timedelta(hours=1, minutes=5), 21.0, 120.0, 0.0)
    assert room.humidity_at == at
    # a mean whose sensor went away is not the room's now; after a day it starts again
    assert room.humidity_mean(later + timedelta(hours=4)) is None
    room.update_humidity(later + timedelta(days=2), 21.0, 45.0, 0.0)
    assert (room.humidity_hours, room.vapour_pressure) == (0.0, pytest.approx(vapour_pressure(21.0, 45.0)))
    # stored and read back; a room stored by an earlier version has none
    assert RoomLearner.from_dict(room.to_dict()) == room
    assert RoomLearner.from_dict({"demand": 10.0}).humidity_mean(NOW) is None


def _learnt(coordinator, forecast: float | None = 0.0) -> None:
    """A learnt heat-up rate (three nights at 1 K/h) and time constant, so only mould caps the setback.

    forecast: the night's forecast outdoor temperature (None: no forecast, the reading now is used).
    """
    coordinator.night_forecast = lambda *args: forecast
    for room in coordinator.learner.rooms.values():
        room.time_constant = 30.0
    coordinator.learner.nights = [
        {"start": _at(day, 21).isoformat(), "end": _at(day + 1, 7).isoformat(), "depth": 1.0, "valid": True,
         "comfort_reached": True, "heat_up_rate": 1.0}
        for day in (5, 6, 7)
    ]


async def test_a_humid_room_keeps_the_night_setback_above_mould(hass: HomeAssistant, entry, areas, freezer) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "manual_heat_loss_coefficient": 200.0})
    await _setup(hass, entry, freezer, _at(10, 18))
    coordinator = entry.runtime_data
    _learnt(coordinator)
    # the living room at 22 °C and 50 % over the day, 0 °C outdoors
    hass.states.async_set("sensor.living_humidity", "50", {"unit_of_measurement": "%"})
    living = coordinator.learner.room(areas["living"])
    living.vapour_pressure, living.humidity_temperature, living.humidity_outdoor = vapour_pressure(22.0, 50.0), 22.0, 0.0
    living.humidity_hours, living.humidity_at = 24.0, _at(10, 20, 25).isoformat()
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    data = coordinator.data
    # 1319 Pa: the corner (15.4 °C) at 75.5 %, close to mould. The 10 h night may take it to
    # (80 × 24 - 75.5 × 14) / 10 = 86.3 %: a corner of 13.3 °C, a room of 19.1 °C
    assert (data.mould_risk, data.mould_surface, data.mould_room) == ("elevated", 75.5, "Living room")
    assert (data.mould_min_temperature, data.mould_min_room) == (19.1, "Living room")
    # the setback keeps the rooms at 19.1 °C instead of 16 °C: 2.5 K below 22 °C at most (rounded once, down)
    assert data.min_room_temperature == pytest.approx(19.08, abs=0.02)
    assert (data.mould_raised, data.depth_cap) == (True, 2.5)
    assert coordinator.learner.night_plan["depth"] <= 2.5
    assert all(option.lowest_temperature >= data.min_room_temperature - 1e-9 for option in data.setback_options)

    state = hass.states.get("sensor.degree_dealer_mould_risk")
    assert float(state.state) == 75.5
    assert (state.attributes["level"], state.attributes["room"], state.attributes["night_min_temperature"]) == (
        "elevated", "Living room", 19.1
    )
    assert (state.attributes["surface_factor"], state.attributes["min_room_temperature_configured"]) == (0.7, 16.0)
    setback = hass.states.get("sensor.degree_dealer_night_setback").attributes
    assert (setback["min_room_temperature"], setback["mould_raised"], setback["mould_room"]) == (19.1, True, "Living room")
    rooms = {room["name"]: room for room in hass.states.get("sensor.degree_dealer_indoor_temperature").attributes["rooms"]}
    assert (rooms["Living room"]["surface_humidity_mean"], rooms["Living room"]["mould_risk"]) == (75.5, "elevated")
    assert rooms["Living room"]["mould_min_temperature"] == 19.1
    # the bathroom has no humidity sensor: nothing known, no limit
    assert (rooms["Bathroom"]["surface_humidity_mean"], rooms["Bathroom"]["mould_min_temperature"]) == (None, None)

    texts = load_texts("en")
    render = lambda template, **values: Template(dd._fill(template, texts, **values), hass).async_render(parse_result=False)  # noqa: E731
    assert render(dd.MOULD, mould="sensor.degree_dealer_mould_risk").strip() == (
        "**Close to a risk of mould** (Living room, 75.5 %): air out after showering, cooking and drying clothes."
    )
    room = render(ROOM, indoor="sensor.degree_dealer_indoor_temperature", area=areas["living"])
    assert "| Humidity at the coldest surface (day) | 75.5 % (elevated) |" in room, room
    assert "| Lowest temperature without mould tonight | 19.1 °C |" in room, room
    setback_text = render(SETBACK, setback="sensor.degree_dealer_night_setback", currency="DKK")
    assert "| Lowest room temperature | 19.1 °C (raised for mould in Living room: 19.1 °C) |" in setback_text, setback_text


async def test_a_dry_house_and_one_without_a_day_yet(hass: HomeAssistant, entry, areas, freezer) -> None:
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "manual_heat_loss_coefficient": 200.0, "surface_temperature_factor": 0.8}
    )
    await _setup(hass, entry, freezer, _at(10, 18))
    coordinator = entry.runtime_data
    _learnt(coordinator)
    # 35 % now, no day's mean yet: the risk is not known, the night uses the air now
    hass.states.async_set("sensor.living_humidity", "35", {"unit_of_measurement": "%"})
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    data = coordinator.data
    assert (data.mould_risk, data.mould_surface) == (None, None)
    assert hass.states.get("sensor.degree_dealer_mould_risk").state == "unknown"
    # a dry room needs far less than the configured 16 °C: not raised
    assert data.mould_min_temperature < 16.0
    assert (data.min_room_temperature, data.mould_raised) == (16.0, False)
    texts = load_texts("en")
    rendered = Template(dd._fill(dd.MOULD, texts, mould="sensor.degree_dealer_mould_risk"), hass).async_render(parse_result=False)
    assert rendered.strip() == texts["mould_status_unknown"]
    setback = Template(dd._fill(SETBACK, texts, setback="sensor.degree_dealer_night_setback", currency="DKK"), hass).async_render(
        parse_result=False
    )
    assert "| Lowest room temperature | 16.0 °C |" in setback, setback


def _humid(coordinator, areas, when: datetime) -> None:
    """The living room at 22 °C and 50 % over the day, the last sample at when."""
    living = coordinator.learner.room(areas["living"])
    living.vapour_pressure, living.humidity_temperature, living.humidity_outdoor = vapour_pressure(22.0, 50.0), 22.0, 0.0
    living.humidity_hours, living.humidity_at = 24.0, when.isoformat()


async def test_a_room_with_a_warmer_setpoint_has_less_to_spare(hass: HomeAssistant, entry, areas, freezer) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "manual_heat_loss_coefficient": 200.0})
    await _setup(hass, entry, freezer, _at(10, 18))
    coordinator = entry.runtime_data
    _learnt(coordinator)
    # the living room is kept at 23 °C, the bathroom at 21 °C: comfort 22 °C
    set_climate(hass, "climate.living_trv", 22.0, 23.0)
    set_climate(hass, "climate.bath_trv", 22.0, 21.0)
    _humid(coordinator, areas, _at(10, 20, 25))
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    data = coordinator.data
    # its night setpoint is 23 - setback: a setback of 23 - 19.1 = 3.9 K at most, so the house at 22 - 3.9
    assert data.comfort == 22.0
    assert data.mould_min_temperature == 19.1
    assert data.min_room_temperature == pytest.approx(19.08 - 1.0, abs=0.02)
    assert (data.depth_cap, coordinator.learner.night_plan["mould"]["mould_min_area"]) == (3.5, areas["living"])
    # in the night the setpoints are the night's (23 - 3 = 20 °C): the values the plan was fixed with stay
    set_climate(hass, "climate.living_trv", 21.0, 20.0)
    set_climate(hass, "climate.bath_trv", 21.0, 18.0)
    await _refresh(hass, entry, freezer, _at(10, 21, 30))
    data = coordinator.data
    assert data.night_running
    assert data.min_room_temperature == pytest.approx(19.08 - 1.0, abs=0.02)
    assert (data.depth_cap, data.mould_min_temperature, data.mould_min_room, data.mould_raised) == (3.5, 19.1, "Living room", True)


async def test_without_a_forecast_the_night_is_taken_colder(hass: HomeAssistant, entry, areas, freezer) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "manual_heat_loss_coefficient": 200.0})
    await _setup(hass, entry, freezer, _at(10, 18))
    coordinator = entry.runtime_data
    _learnt(coordinator, forecast=None)
    _humid(coordinator, areas, _at(10, 20, 25))
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    data = coordinator.data
    # 0 °C now, 0 °C over the day: the night at -3 °C, where 22 °C and 50 % need 22.0 °C all night
    assert (data.night_outdoor, data.night_outdoor_source) == (0.0, "current")
    assert data.mould_min_temperature == 22.0
    assert data.depth_cap == 0.0


@pytest.mark.parametrize("living", ["unavailable", "off"])
async def test_a_thermostat_away_counts_one_turned_off_does_not(
    hass: HomeAssistant, entry, areas, freezer, living: str
) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "manual_heat_loss_coefficient": 200.0})
    await _setup(hass, entry, freezer, _at(10, 18))
    coordinator = entry.runtime_data
    _learnt(coordinator)
    coordinator.learner.comfort = 22.0
    _humid(coordinator, areas, _at(10, 20, 25))
    hass.states.async_set("climate.living_trv", living, {"current_temperature": 22.0} if living == "off" else {})
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    data = coordinator.data
    if living == "unavailable":
        # its setpoint is not known: taken as comfort, the room still sets the limit
        assert (data.mould_min_temperature, data.mould_raised) == (19.1, True)
        assert data.min_room_temperature == pytest.approx(19.08, abs=0.02)
    else:
        # an unheated room is not set back: no limit from it
        assert (data.mould_min_temperature, data.mould_raised, data.min_room_temperature) == (None, False, 16.0)


@pytest.mark.parametrize(
    ("comfort", "setpoint", "limit", "cap"),
    [
        # a room at 21 °C may go 2.996 K down: 2.5 K, though the comfort rounds to 21 °C
        (20.996, 21.0, 18.004, 2.5),
        # a thermostat that does not answer counts as at comfort: 2.9999 K to spare is 2.5 K
        (20.9999, None, 18.0, 2.5),
        (21.0, None, 18.0, 3.0),
        (21.0, 21.0, 18.0, 3.0),
    ],
)
async def test_the_mould_limit_is_not_passed_by_a_rounding(
    hass: HomeAssistant, entry, areas, freezer, monkeypatch, comfort: float, setpoint: float | None, limit: float, cap: float
) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "manual_heat_loss_coefficient": 200.0})
    await _setup(hass, entry, freezer, _at(10, 18))
    coordinator = entry.runtime_data
    _learnt(coordinator)
    monkeypatch.setattr("custom_components.degree_dealer.coordinator.night_plan.night_min_temperature", lambda *args: limit)
    coordinator.learner.comfort = comfort
    _humid(coordinator, areas, _at(10, 20, 25))
    # the comfort is the mean day setpoint: the bathroom (no humidity sensor) makes it the comfort
    set_climate(hass, "climate.bath_trv", 21.0, comfort if setpoint is None else 2 * comfort - setpoint)
    if setpoint is None:
        hass.states.async_set("climate.living_trv", "unavailable", {})
    else:
        set_climate(hass, "climate.living_trv", 21.0, setpoint)
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    data = coordinator.data
    assert data.comfort == pytest.approx(comfort, abs=1e-9)
    assert (data.mould_raised, data.depth_cap) == (True, cap)


@pytest.mark.parametrize("mean", [True, False])
async def test_without_the_night_outdoor_temperature_there_is_no_setback(
    hass: HomeAssistant, entry, areas, freezer, mean: bool
) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "manual_heat_loss_coefficient": 200.0})
    await _setup(hass, entry, freezer, _at(10, 18))
    coordinator = entry.runtime_data
    _learnt(coordinator, forecast=None)
    hass.states.async_set("sensor.living_humidity", "50", {"unit_of_measurement": "%"})
    if mean:
        _humid(coordinator, areas, _at(10, 20, 25))
    # without a mean: the outdoor temperature gone for more than a day, only the humidity now
    hass.states.async_set(OUTDOOR, "unavailable")
    await _switch(hass, True)
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    data = coordinator.data
    # how humid the corners get is not known: no setback below comfort, not even a test night
    assert data.night_outdoor is None
    assert (data.min_room_temperature, data.mould_raised, data.mould_no_outdoor, data.depth_cap) == (22.0, True, True, 0.0)
    plan = coordinator.learner.night_plan
    assert plan is None or plan["depth"] == 0.0
    setback = Template(dd._fill(SETBACK, load_texts("en"), setback="sensor.degree_dealer_night_setback", currency="DKK"), hass)
    assert "| Lowest room temperature | 22.0 °C (raised for mould: no outdoor temperature) |" in setback.async_render(parse_result=False)


async def test_an_open_window_and_a_mean_hours_old_still_limit_the_night(hass: HomeAssistant, entry, areas, freezer) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "manual_heat_loss_coefficient": 200.0})
    await _setup(hass, entry, freezer, _at(10, 18))
    coordinator = entry.runtime_data
    _learnt(coordinator)
    # the window has been open since 17:00, the last humidity sample is from 16:00
    freezer.move_to(_at(10, 17))
    hass.states.async_set("binary_sensor.living_window", "on")
    hass.states.async_set("sensor.living_humidity", "50", {"unit_of_measurement": "%"})
    _humid(coordinator, areas, _at(10, 16))
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    data = coordinator.data
    living = next(room for room in data.rooms if room.name == "Living room")
    assert living.window_open
    # no risk now (the air is outdoor air, the mean is old), but the night is judged with the day's air
    assert (living.mould_risk, living.surface_humidity) == (None, None)
    assert (data.mould_min_temperature, data.mould_raised) == (19.1, True)


def _rooms_section(config: dict) -> list[dict]:
    title = load_texts("en")["section_rooms"]
    return next(section["cards"] for section in config["views"][-1]["sections"] if section["cards"][0].get("heading") == title)


def test_the_rooms_part_of_the_analysis_has_the_mould_row_and_advice() -> None:
    sensors = {key: f"sensor.dd_{key}" for key in dd.SENSOR_KEYS}
    config = dd.build_dashboard(load_texts("en"), sensors, {}, [], "DKK")
    rooms = _rooms_section(config)
    status = next(card for card in rooms if card["type"] == "custom:degree-dealer-status-card")
    assert status["entities"] == [{"entity": "sensor.dd_mould_risk", "name": {"type": "entity"}}]
    assert any(card["type"] == "custom:degree-dealer-markdown-card" and "sensor.dd_mould_risk" in card["content"] for card in rooms)
    # without the sensor (not created yet): no row, no advice
    sensors["mould_risk"] = None
    rooms = _rooms_section(dd.build_dashboard(load_texts("en"), sensors, {}, [], "DKK"))
    assert [card["type"] for card in rooms] == ["custom:degree-dealer-heading-card", "custom:degree-dealer-markdown-card"]
