"""The faults and hints in a running integration: sensor, repairs, advice and dashboard."""
from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.template import Template
from homeassistant.util import dt as dt_util

from custom_components.degree_dealer import dashboard as dd
from custom_components.degree_dealer.const import CONF_WEATHER, ROOM_EXCLUDE
from custom_components.degree_dealer.dashboard import HEALTH, MODEL, MOULD, ROOM, load_texts

from .conftest import set_climate, set_plant

LIVING, BATH = "climate.living_trv", "climate.bath_trv"
SENSOR = "sensor.degree_dealer_heating_problems"


async def _setup(hass: HomeAssistant, entry: Any, **options: Any) -> Any:
    set_plant(hass)
    set_climate(hass, LIVING, 18.0, 21.0, "heating")
    set_climate(hass, BATH, 23.0, 23.0)
    hass.states.async_set("sensor.living_temperature", "18.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.living_humidity", "70", {"unit_of_measurement": "%"})
    hass.states.async_set("sensor.living_heating_power", "100", {"unit_of_measurement": "%"})
    if options:
        hass.config_entries.async_update_entry(entry, options={**entry.options, **options})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry.runtime_data


def _kinds(data: Any) -> list[tuple[str, str | None]]:
    return [(item["kind"], item["entity_id"]) for item in data.problems]


def _render(hass: HomeAssistant, template: str, entry: Any) -> str:
    names = {"problems": SENSOR, "indoor": "sensor.degree_dealer_indoor_temperature", "mould": "sensor.degree_dealer_mould_risk"}
    names |= {"heat_loss": "sensor.degree_dealer_heat_loss_coefficient", "area": entry.options["rooms"][0]["area_id"]}
    return Template(dd._fill(template, load_texts("en"), **names), hass).async_render(parse_result=False)


async def test_a_cold_radiator_is_a_repair_and_left_out_of_the_advice(hass: HomeAssistant, entry) -> None:  # type: ignore[no-untyped-def]
    rooms = [{**room, ROOM_EXCLUDE: False} for room in entry.options["rooms"]]
    coordinator = await _setup(hass, entry, rooms=rooms)
    assert hass.states.get(SENSOR).state == "0"
    # the bathroom has neither a valve position nor a sensor of its own, the living room's thermostat is not known yet
    text = _render(hass, HEALTH, entry)
    assert "No faults found" in text and "Not fully checked" in text and "Living room, Bathroom" in text

    learner = coordinator.learner.room(rooms[0]["area_id"])
    learner.cold_since = (dt_util.now() - timedelta(hours=5)).isoformat()
    set_plant(hass, ret=40.0)
    before = coordinator.calculate(dt_util.now(), learn=False)
    assert before.advice.reason == "return_starved"
    learner.valve = {"cold": {LIVING: 2}}
    data = coordinator.calculate(dt_util.now(), learn=False)
    assert _kinds(data) == [("cold_radiator", LIVING)]
    assert data.advice.reason != "return_starved"
    assert data.rooms[0].exclude

    issue_id = f"cold_radiator_{entry.entry_id}"
    coordinator.async_set_updated_data(data)
    coordinator._update_issues(data)
    await hass.async_block_till_done()
    assert LIVING in ir.async_get(hass).async_get_issue("degree_dealer", issue_id).translation_placeholders["rooms"]
    assert "the radiator stays cold" in _render(hass, HEALTH, entry)

    # every radiator cold: the water does not reach them, so the advice still counts them
    coordinator.learner.room(rooms[1]["area_id"]).valve = {"cold": {BATH: 2}}
    assert not any(room.exclude for room in coordinator.calculate(dt_util.now(), learn=False).rooms)

    learner.valve = coordinator.learner.room(rooms[1]["area_id"]).valve = {}
    coordinator._update_issues(coordinator.calculate(dt_util.now(), learn=False))
    assert ir.async_get(hass).async_get_issue("degree_dealer", issue_id) is None


async def test_a_thermostat_offline_silent_or_low(hass: HomeAssistant, entry, freezer) -> None:  # type: ignore[no-untyped-def]
    freezer.move_to("2026-01-10 18:00:00+00:00")  # no clock change within the hours added below
    coordinator = await _setup(hass, entry)
    now = dt_util.now()
    hass.states.async_set(LIVING, "unavailable")
    assert _kinds(coordinator.calculate(now, learn=False)) == []  # not at once
    assert ("offline", LIVING) in _kinds(coordinator.calculate(now + timedelta(minutes=61), learn=False))
    set_climate(hass, LIVING, 18.0, 21.0)
    assert _kinds(coordinator.calculate(now + timedelta(minutes=62), learn=False)) == []
    assert ("silent", LIVING) in _kinds(coordinator.calculate(now + timedelta(hours=25), learn=False))

    registry = er.async_get(hass)
    device_id = registry.async_get(LIVING).device_id
    battery = registry.async_get_or_create("sensor", "test", "trv_battery", device_id=device_id, suggested_object_id="trv_battery")
    hass.states.async_set(battery.entity_id, "15", {"device_class": "battery", "unit_of_measurement": "%"})
    assert _kinds(coordinator.calculate(now, learn=False)) == [("battery", LIVING)]
    for value in ("80", "unknown"):
        hass.states.async_set(battery.entity_id, value, {"device_class": "battery", "unit_of_measurement": "%"})
        assert _kinds(coordinator.calculate(now, learn=False)) == []


async def test_no_progress_only_well_below_the_setpoint(hass: HomeAssistant, entry) -> None:  # type: ignore[no-untyped-def]
    coordinator = await _setup(hass, entry)
    now = dt_util.now()
    coordinator.learner.room(entry.options["rooms"][0]["area_id"]).heating = {
        "start": now.isoformat(), "temp0": 18.0, "mark": 18.0, "seen": now.isoformat(), "mark_at": (now - timedelta(hours=3)).isoformat()
    }
    assert _kinds(coordinator.calculate(now, learn=False)) == [("no_progress", None)]
    hass.states.async_set("sensor.living_temperature", "20.7", {"unit_of_measurement": "°C"})
    assert _kinds(coordinator.calculate(now, learn=False)) == []


@pytest.mark.parametrize(("humidity", "helps", "text"), [(80, True, "airing dries the room now"), (None, None, "")])
async def test_airing_needs_the_outdoor_humidity(hass: HomeAssistant, entry, humidity, helps, text) -> None:  # type: ignore[no-untyped-def]
    hass.states.async_set("weather.home", "cloudy", {"temperature": 2.0, "temperature_unit": "°C", "humidity": humidity})
    coordinator = await _setup(hass, entry, **{CONF_WEATHER: "weather.home"})
    room = coordinator.data.rooms[0]
    assert (room.airing or {}).get("helps") is helps
    assert text in _render(hass, MOULD, entry)
    assert "Learning" in _render(hass, ROOM, entry)


async def test_suggestion_and_months_on_the_dashboard(hass: HomeAssistant, entry) -> None:  # type: ignore[no-untyped-def]
    coordinator = await _setup(hass, entry)
    area_id = entry.options["rooms"][0]["area_id"]
    now = dt_util.now()
    # three dates of the same kind (weekdays or weekend) within the last three weeks
    kind = now.weekday() >= 5
    days = [now - timedelta(days=days) for days in range(1, 21) if ((now - timedelta(days=days)).weekday() >= 5) == kind][:3]
    coordinator.control.room(area_id).manual = [[day.replace(hour=6, minute=0).isoformat(), 22.0] for day in days]
    coordinator.async_set_updated_data(coordinator.calculate(now, learn=False))
    await hass.async_block_till_done()
    assert coordinator.data.suggestions[0]["temperature"] == 22.0
    text = _render(hass, HEALTH, entry)
    assert "06:00" in text and "22.0 °C" in text and "3 dates set by hand" in text

    start = (now - timedelta(days=60)).replace(day=1)
    for number in range(20):
        day = (start + timedelta(days=number)).date().isoformat()
        coordinator.learner.days.append({"date": day, "outdoor": 2.0, "indoor": 21.0, "samples": 288})
        coordinator.learner.meter_days[day] = 45.0
    coordinator.async_set_updated_data(coordinator.calculate(now, learn=False))
    await hass.async_block_till_done()
    assert coordinator.data.degree_months[0]["degree_days"] == 380
    assert f"| {start:%Y-%m} | 20 | 900 | 380 |" in _render(hass, MODEL, entry)


async def test_a_stove_pauses_the_learning(hass: HomeAssistant, entry) -> None:  # type: ignore[no-untyped-def]
    coordinator = await _setup(hass, entry)
    learner = coordinator.learner.room(entry.options["rooms"][0]["area_id"])
    learner.valve_open_at = None
    now = dt_util.now()
    hass.states.async_set("sensor.living_heating_power", "0", {"unit_of_measurement": "%"})
    learner.extra = {}
    learner.valve_open_at = None
    coordinator.calculate(now + timedelta(minutes=5))
    for minutes, value in ((10, "18.4"), (15, "18.9")):
        hass.states.async_set("sensor.living_temperature", value, {"unit_of_measurement": "°C"})
        data = coordinator.calculate(now + timedelta(minutes=minutes))
    assert data.rooms[0].extra_heat
    assert data.rooms[0].learning == "extra_heat"
    assert "a stove, the sun or a shower" in Template(
        dd._fill(ROOM, load_texts("en"), indoor="sensor.x", area=data.rooms[0].area_id).replace(
            "(state_attr('sensor.x', 'rooms') or [])", str([data.rooms[0].as_dict()])
        ),
        hass,
    ).async_render(parse_result=False)


async def test_a_cold_radiator_and_a_leak_through_the_updates(hass: HomeAssistant, entry, freezer) -> None:  # type: ignore[no-untyped-def]
    # the clock follows the updates: the states' age is measured against it
    freezer.move_to("2026-01-11 06:00:00+00:00")  # 22:00 on 10 January in the tests' time zone
    coordinator = await _setup(hass, entry)
    learner = coordinator.learner.room(entry.options["rooms"][0]["area_id"])
    learner.valve = {"near": [LIVING]}
    now = dt_util.now()

    def run(hours: float, valve: int, thermostat: float, room: float) -> Any:
        nonlocal now
        for _ in range(int(hours * 12)):
            now += timedelta(minutes=5)
            freezer.move_to(now)
            hass.states.async_set("sensor.living_heating_power", str(valve), {"unit_of_measurement": "%"})
            hass.states.async_set("sensor.living_temperature", str(room), {"unit_of_measurement": "°C"})
            set_climate(hass, LIVING, thermostat, 21.0)
            data = coordinator.calculate(now)
        return data

    run(1.5, 0, 18.0, 18.0)
    assert ("cold_radiator", LIVING) in _kinds(run(4.5, 100, 18.1, 18.0))
    assert ("cold_radiator", LIVING) not in _kinds(run(0.2, 100, 20.0, 18.0))
    learner.valve["rest"] = {LIVING: [0.4, 0.5, 0.6]}
    now = now.replace(hour=20)
    run(0.5, 60, 26.0, 21.0)
    assert ("leaking_valve", LIVING) in _kinds(run(6.5, 0, 25.0, 21.0))
    now = (now + timedelta(days=1)).replace(hour=20)
    run(0.5, 60, 26.0, 21.0)
    assert ("leaking_valve", LIVING) not in _kinds(run(6.5, 0, 21.5, 21.0))


async def test_one_valve_sensor_for_two_thermostats_judges_neither(hass: HomeAssistant, entry) -> None:  # type: ignore[no-untyped-def]
    rooms = [dict(entry.options["rooms"][0], climate_entity_ids=[LIVING, BATH])]
    coordinator = await _setup(hass, entry, rooms=rooms)
    reading = coordinator._snapshot.rooms[0][1]
    assert reading.demand == 100.0 and reading.valve_min is None and reading.valve_max is None


async def test_a_device_that_reports_is_not_silent(hass: HomeAssistant, entry, freezer) -> None:  # type: ignore[no-untyped-def]
    coordinator = await _setup(hass, entry)
    freezer.tick(timedelta(hours=25))
    set_climate(hass, BATH, 23.0, 23.0)
    hass.states.async_set("sensor.living_trv_temperature", "18.0", {"unit_of_measurement": "°C"})
    assert _kinds(coordinator.calculate(dt_util.now(), learn=False)) == []
