"""The night setback is worked out with the weather entity's hourly forecast for the night."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

import pytest

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.template import Template
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.degree_dealer import dashboard as dd
from custom_components.degree_dealer.const import CONF_NIGHT_END, CONF_NIGHT_START, CONF_OUTDOOR, CONF_WEATHER
from custom_components.degree_dealer.coordinator import _celsius, night_plan as night_plan_module, parse_forecast
from custom_components.degree_dealer.coordinator.data import FORECAST_TIMEOUT
from custom_components.degree_dealer.learning import UNIT_CHANGES_MAX, HouseLearner

from .conftest import OUTDOOR, RETURN, SUPPLY, set_climate, set_plant

SETBACK = "sensor.degree_dealer_night_setback"
WEATHER = "weather.home"
HOURLY = 2  # WeatherEntityFeature.FORECAST_HOURLY


def _at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 1, day, hour, minute, tzinfo=dt_util.get_default_time_zone())


def _forecast(first: datetime, temperatures: list[float]) -> list[dict[str, Any]]:
    """An answer of weather.get_forecasts as Home Assistant gives it (UTC times as text)."""
    return [
        {"datetime": dt_util.as_utc(first + timedelta(hours=index)).isoformat(), "temperature": value, "condition": "cloudy"}
        for index, value in enumerate(temperatures)
    ]


class FakeWeather:
    """weather.get_forecasts for one entity; it can fail or answer nothing."""

    def __init__(
        self, hass: HomeAssistant, forecast: list[dict[str, Any]], features: int = HOURLY, entity: bool = True
    ) -> None:
        self.forecast = forecast
        self.fail = False
        # what the provider raises (not a HomeAssistantError: the weather service passes it on)
        self.error: Exception | None = None
        self.hang = False
        self.calls: list[dict[str, Any]] = []
        if entity:
            self.add_entity(hass, features)
        hass.services.async_register("weather", "get_forecasts", self._handle, supports_response=SupportsResponse.ONLY)

    @staticmethod
    def add_entity(hass: HomeAssistant, features: int = HOURLY, unit: str = "°C") -> None:
        hass.states.async_set(
            WEATHER, "cloudy", {"temperature": 0.0, "temperature_unit": unit, "supported_features": features}
        )

    async def _handle(self, call: ServiceCall) -> dict[str, Any]:
        self.calls.append(dict(call.data))
        if self.fail:
            raise HomeAssistantError("the weather service is down")
        if self.error is not None:
            raise self.error
        if self.hang:
            await asyncio.Event().wait()  # never answers
        return {WEATHER: {"forecast": self.forecast}}


async def _setup(hass: HomeAssistant, entry, freezer, when: datetime, monkeypatch) -> list[float]:
    """The entry with a learnt house, a weather entity and the outdoor sensor at 0 °C.

    Returns the outdoor temperatures plan_setback was called with.
    """
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            CONF_NIGHT_START: "21:00:00",
            CONF_NIGHT_END: "07:00:00",
            CONF_WEATHER: WEATHER,
            "manual_heat_loss_coefficient": 200.0,
        },
    )
    used: list[float] = []
    plan_setback = night_plan_module.plan_setback

    def recording(inputs, *args):
        used.append(inputs.outdoor)
        return plan_setback(inputs, *args)

    monkeypatch.setattr(night_plan_module, "plan_setback", recording)
    freezer.move_to(when)
    set_plant(hass, outdoor=0)
    set_climate(hass, "climate.living_trv", 22.0, 22.0, "idle")
    set_climate(hass, "climate.bath_trv", 22.0, 22.0, "idle")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    for room in coordinator.learner.rooms.values():
        room.time_constant = 30.0
    return used


async def _refresh(hass: HomeAssistant, entry, freezer, when: datetime) -> None:
    freezer.move_to(when)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


async def test_the_night_is_worked_out_with_the_forecast(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    # -1 °C in the evening and -6 °C through the night; the outdoor sensor reads 0 °C now, 1 K
    # above the forecast: the night is 5 K colder than now, from the sensor's level
    weather = FakeWeather(hass, _forecast(_at(10, 18), [-1.0] * 3 + [-6.0] * 10 + [-1.0] * 5))
    used = await _setup(hass, entry, freezer, _at(10, 18), monkeypatch)
    await _refresh(hass, entry, freezer, _at(10, 20, 5))
    data = entry.runtime_data.data
    assert (data.night_outdoor, data.night_outdoor_source) == (-5.0, "forecast")
    assert data.outdoor == 0.0  # the current value stays what the sensor says
    assert used[-1] == -5.0
    state = hass.states.get(SETBACK)
    assert (state.attributes["outdoor_temperature"], state.attributes["outdoor_source"]) == (-5.0, "forecast")
    # the plan fixed for the night tells what it was worked out with
    plan = entry.runtime_data.learner.night_plan
    assert (plan["outdoor"], plan["outdoor_source"]) == (-5.0, "forecast")
    # asked for the hourly forecast of the chosen entity, not on every update
    assert weather.calls == [{"entity_id": WEATHER, "type": "hourly"}] * len(weather.calls)
    assert len(weather.calls) == 2  # at 18:00 and again 30 minutes or more later (20:05)


async def test_the_later_nights_are_planned_with_their_own_forecast(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    # 0 °C in the days; the night of the 10th -2 °C, of the 11th -6 °C; the forecast ends before the night of the 12th
    temperatures = [0.0] * 3 + [-2.0] * 10 + [0.0] * 14 + [-6.0] * 10 + [0.0] * 14
    FakeWeather(hass, _forecast(_at(10, 18), temperatures))
    used = await _setup(hass, entry, freezer, _at(10, 18), monkeypatch)
    coordinator = entry.runtime_data
    statuses = {status.area_id: status.mould_min_temperature for status in coordinator.data.rooms}
    used.clear()
    await _refresh(hass, entry, freezer, _at(10, 18, 30))
    data = coordinator.data
    assert data.night_outdoor == -2.0
    # the night of the 11th from its own forecast, as the coming night would be planned now; the 12th has none
    [later] = data.later_nights
    assert (later["start"], later["end"]) == (_at(11, 21).isoformat(), _at(12, 7).isoformat())
    assert later["outdoor"] == -6.0 and later["mode"] == "advice" and later["depth"] > 0
    assert used == [-2.0, -6.0]
    # nothing stored changes: tonight has no plan yet, and the rooms show the coming night's mould limit
    assert coordinator.learner.night_plan is None
    assert {status.area_id: status.mould_min_temperature for status in data.rooms} == statuses
    # the plan shown sets the night of the 11th back, as a preview, and the 12th is not planned yet
    rows = hass.states.get("sensor.degree_dealer_weekly_plan").attributes["next_days"]
    nights = {row["start"]: (row["reason"], row["fixed"]) for row in rows if row["reason"] in ("night", "night_unplanned")}
    assert nights[_at(11, 21).isoformat()] == ("night", False)
    assert nights[_at(12, 21).isoformat()] == ("night_unplanned", True)


async def test_a_stale_forecast_plans_no_later_night(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    weather = FakeWeather(hass, _forecast(_at(10, 18), [0.0] * 3 + [-2.0] * 10 + [0.0] * 14 + [-6.0] * 10 + [0.0] * 14))
    await _setup(hass, entry, freezer, _at(10, 18), monkeypatch)
    await _refresh(hass, entry, freezer, _at(10, 18, 5))
    assert entry.runtime_data.data.later_nights
    # the weather service fails: the last forecast is kept until it is three hours old, then nothing is planned ahead
    weather.fail = True
    await _refresh(hass, entry, freezer, _at(10, 21, 30))
    assert entry.runtime_data.data.night_outdoor_source == "current"
    assert entry.runtime_data.data.later_nights == []


async def test_the_later_nights_step_the_tests_up_and_follow_the_weekly_plan(
    hass: HomeAssistant, entry, freezer, monkeypatch
) -> None:
    # Saturday the 10th; Sunday's day temperature 2 K above Saturday's
    hass.config_entries.async_update_entry(entry, options={**entry.options, "day_temperature_sunday": 23.0, "day_temperature_saturday": 21.0})
    FakeWeather(hass, _forecast(_at(10, 18), [-2.0] * 80))
    await _setup(hass, entry, freezer, _at(10, 18), monkeypatch)
    coordinator = entry.runtime_data
    coordinator.control.enabled = True
    coordinator.learner.exploring = True
    # 1 K went well (and learnt the heat-up rate); 2 K has two nights whose mornings were not judged
    coordinator.learner.nights = [
        {"start": _at(day, 21).isoformat(), "end": _at(day + 1, 7).isoformat(), "depth": 1.0, "valid": True,
         "comfort_reached": True, "heat_up_rate": 1.0}
        for day in (5, 6, 7)
    ] + [
        {"start": _at(day, 21).isoformat(), "end": _at(day + 1, 7).isoformat(), "depth": 2.0, "valid": True, "comfort_reached": None}
        for day in (8, 9)
    ]
    await _refresh(hass, entry, freezer, _at(10, 18, 30))
    data = coordinator.data
    assert (data.night_preview["mode"], data.night_preview["depth"]) == ("test", 2.0)
    # tonight is 2 K's third night: the next night tries 3 K, as the tests would after it
    first, second = data.later_nights
    assert (first["mode"], first["depth"]) == ("test", 3.0)
    assert second["mode"] == "test"
    # with the control on the night after Sunday sets back from Sunday's day temperature, Monday's from Saturday's
    assert first["comfort"] == pytest.approx(data.comfort + 2.0)
    assert second["comfort"] == pytest.approx(data.comfort)
    assert coordinator.learner.nights[-1]["start"] == _at(9, 21).isoformat()  # nothing stored is added


async def test_a_test_night_still_heating_up_counts_for_the_later_nights(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    FakeWeather(hass, _forecast(_at(10, 6), [-2.0] * 90))
    await _setup(hass, entry, freezer, _at(10, 6), monkeypatch)
    coordinator = entry.runtime_data
    coordinator.learner.exploring = True
    coordinator.learner.nights = [
        {"start": _at(day, 21).isoformat(), "end": _at(day + 1, 7).isoformat(), "depth": 1.0, "valid": True,
         "comfort_reached": True, "heat_up_rate": 1.0}
        for day in (5, 6, 7)
    ] + [{"start": _at(8, 21).isoformat(), "end": _at(9, 7).isoformat(), "depth": 2.0, "valid": True, "comfort_reached": None}]
    # last night's 2 K test heats up after it until 10:00: its record comes when the watch ends
    coordinator.learner.night = {"start": _at(9, 21).isoformat(), "end": _at(10, 7).isoformat(), "plan": "test"}
    coordinator.learner.heat_after_plan = {
        "start": _at(9, 21).isoformat(), "end": _at(10, 7).isoformat(), "depth": 2.0, "mode": "test", "heat_after": True,
        "recovery_start": _at(10, 7).isoformat(), "warm_at": _at(10, 10).isoformat(),
    }
    monkeypatch.setattr(coordinator.learner, "observe_night", lambda *args, **kwargs: None)  # the watch goes on
    await _refresh(hass, entry, freezer, _at(10, 8))
    data = coordinator.data
    assert (data.night_preview["mode"], data.night_preview["depth"]) == ("test", 2.0)
    # 2 K: the stored night, last night and tonight make three: the next night tries 3 K
    assert (data.later_nights[0]["mode"], data.later_nights[0]["depth"]) == ("test", 3.0)


async def test_the_forecast_is_read_at_most_every_half_hour(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    weather = FakeWeather(hass, _forecast(_at(10, 18), [-6.0] * 18))
    await _setup(hass, entry, freezer, _at(10, 18), monkeypatch)
    await _refresh(hass, entry, freezer, _at(10, 18, 10))
    await _refresh(hass, entry, freezer, _at(10, 18, 25))
    assert len(weather.calls) == 1
    await _refresh(hass, entry, freezer, _at(10, 18, 30))
    assert len(weather.calls) == 2


async def test_a_failing_forecast_keeps_the_last_one_until_it_is_old(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    weather = FakeWeather(hass, _forecast(_at(10, 18), [-2.0] * 3 + [-6.0] * 15))
    await _setup(hass, entry, freezer, _at(10, 18), monkeypatch)
    weather.fail = True
    await _refresh(hass, entry, freezer, _at(10, 20, 5))
    data = entry.runtime_data.data
    assert (data.night_outdoor, data.night_outdoor_source) == (-4.0, "forecast")
    # more than three hours after the last answer: the current outdoor temperature again
    await _refresh(hass, entry, freezer, _at(10, 21, 5))
    data = entry.runtime_data.data
    assert (data.night_outdoor, data.night_outdoor_source) == (0.0, "current")
    assert len(weather.calls) == 3


async def test_a_provider_error_does_not_stop_the_advice(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    weather = FakeWeather(hass, _forecast(_at(10, 18), [-6.0] * 18))
    weather.error = KeyError("hourly")  # what a provider can raise; the weather service passes it on
    await _setup(hass, entry, freezer, _at(10, 18), monkeypatch)
    assert entry.runtime_data.last_update_success
    data = entry.runtime_data.data
    assert (data.night_outdoor, data.night_outdoor_source) == (0.0, "current")
    assert hass.states.get(SETBACK).state != "unavailable"


async def test_a_provider_that_hangs_is_given_up(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    weather = FakeWeather(hass, _forecast(_at(10, 18), [-2.0] * 3 + [-6.0] * 15))
    await _setup(hass, entry, freezer, _at(10, 18), monkeypatch)
    weather.hang = True
    coordinator = entry.runtime_data
    freezer.move_to(_at(10, 18, 30))
    refresh = hass.async_create_task(coordinator.async_refresh())
    for _ in range(100):  # until the service is called
        if len(weather.calls) == 2:
            break
        await asyncio.sleep(0)
    assert len(weather.calls) == 2
    assert not refresh.done()
    # the test clock drives the event loop's timers: past the timeout the call is given up
    freezer.tick(timedelta(seconds=FORECAST_TIMEOUT + 1))
    async_fire_time_changed(hass)
    await refresh
    assert coordinator.last_update_success
    # the forecast read at 18:00 is still fresh
    assert coordinator.data.night_outdoor_source == "forecast"


async def test_a_weather_entity_that_appears_later_is_read_at_once(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    # Home Assistant is starting: the weather integration has not created its entity yet
    weather = FakeWeather(hass, _forecast(_at(10, 18), [-2.0] * 3 + [-6.0] * 15), entity=False)
    await _setup(hass, entry, freezer, _at(10, 18), monkeypatch)
    assert weather.calls == []
    FakeWeather.add_entity(hass)
    await _refresh(hass, entry, freezer, _at(10, 18, 5))
    assert len(weather.calls) == 1
    assert entry.runtime_data.data.night_outdoor_source == "forecast"


async def test_a_forecast_in_fahrenheit_is_worked_out_in_celsius(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    # -2 °C in the evening and -6 °C through the night, in °F: read as °F the night would be 7.2 K colder
    FakeWeather(hass, _forecast(_at(10, 18), [28.4] * 3 + [21.2] * 15), entity=False)
    FakeWeather.add_entity(hass, unit="°F")
    used = await _setup(hass, entry, freezer, _at(10, 18), monkeypatch)
    await _refresh(hass, entry, freezer, _at(10, 20, 5))
    data = entry.runtime_data.data
    # as the same forecast in °C (test_a_failing_forecast_keeps_the_last_one_until_it_is_old)
    assert (data.night_outdoor, data.night_outdoor_source) == (pytest.approx(-4.0), "forecast")
    assert used[-1] == pytest.approx(-4.0)


async def test_a_weather_entity_in_fahrenheit_alone_gives_the_night_in_celsius(
    hass: HomeAssistant, entry, freezer, monkeypatch
) -> None:
    """No outdoor sensor: the outdoor temperature now and the forecast's change both come from the °F entity."""
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_OUTDOOR: None})
    # -2 °C now and in the evening, -6 °C through the night
    FakeWeather(hass, _forecast(_at(10, 18), [28.4] * 3 + [21.2] * 15), entity=False)
    freezer.move_to(_at(10, 18))
    hass.states.async_set(WEATHER, "cloudy", {"temperature": 28.4, "temperature_unit": "°F", "supported_features": HOURLY})
    used = await _setup(hass, entry, freezer, _at(10, 18), monkeypatch)
    freezer.move_to(_at(10, 20, 5))
    hass.states.async_set(WEATHER, "cloudy", {"temperature": 28.5, "temperature_unit": "°F", "supported_features": HOURLY})
    await _refresh(hass, entry, freezer, _at(10, 20, 5))
    data = entry.runtime_data.data
    assert data.outdoor == pytest.approx(-1.944, abs=0.001)
    # now plus the forecast's change from now (-2 °C) to the night (-6 °C)
    assert (data.night_outdoor, data.night_outdoor_source) == (pytest.approx(-5.9, abs=0.05), "forecast")
    assert used[-1] == pytest.approx(data.night_outdoor)


@pytest.mark.parametrize("unit", [None, "°Ré", ["°C"]])
async def test_a_forecast_without_a_known_unit_is_not_used(hass: HomeAssistant, entry, freezer, monkeypatch, unit) -> None:
    weather = FakeWeather(hass, _forecast(_at(10, 18), [-2.0] * 3 + [-6.0] * 15), entity=False)
    attributes = {"temperature": 0.0, "supported_features": HOURLY}
    if unit is not None:
        attributes["temperature_unit"] = unit
    hass.states.async_set(WEATHER, "cloudy", attributes)
    await _setup(hass, entry, freezer, _at(10, 18), monkeypatch)
    assert weather.calls == []
    assert entry.runtime_data.data.night_outdoor_source == "current"


async def test_a_forecast_without_a_value_for_now_is_not_used(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    # it starts at 20:00: nothing to compare the outdoor value at 18:00 with
    FakeWeather(hass, _forecast(_at(10, 20), [-6.0] * 16))
    used = await _setup(hass, entry, freezer, _at(10, 18), monkeypatch)
    await _refresh(hass, entry, freezer, _at(10, 18, 5))
    assert entry.runtime_data.data.night_outdoor_source == "current"
    assert used[-1] == 0.0
    # from 19:00 the next hour is close enough
    await _refresh(hass, entry, freezer, _at(10, 19, 10))
    assert entry.runtime_data.data.night_outdoor_source == "forecast"


async def test_another_weather_entity_forgets_the_forecast(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    FakeWeather(hass, _forecast(_at(10, 18), [-2.0] * 3 + [-6.0] * 15))
    await _setup(hass, entry, freezer, _at(10, 18), monkeypatch)
    assert entry.runtime_data.data.night_outdoor_source == "forecast"
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_WEATHER: "weather.other"})
    await hass.async_block_till_done()
    await _refresh(hass, entry, freezer, _at(10, 18, 5))
    assert entry.runtime_data.data.night_outdoor_source == "current"


async def test_an_empty_or_broken_answer_is_no_forecast(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    FakeWeather(hass, [{"datetime": "not a time", "temperature": -6.0}, {"temperature": "cold"}])
    used = await _setup(hass, entry, freezer, _at(10, 18), monkeypatch)
    await _refresh(hass, entry, freezer, _at(10, 18, 5))
    data = entry.runtime_data.data
    assert (data.night_outdoor, data.night_outdoor_source) == (0.0, "current")
    assert used[-1] == 0.0
    assert hass.states.get(SETBACK).attributes["outdoor_source"] == "current"


async def test_a_forecast_that_does_not_reach_through_the_night_is_not_used(
    hass: HomeAssistant, entry, freezer, monkeypatch
) -> None:
    # ends at midnight: three of the night's ten hours
    FakeWeather(hass, _forecast(_at(10, 18), [-6.0] * 6))
    await _setup(hass, entry, freezer, _at(10, 18), monkeypatch)
    data = entry.runtime_data.data
    assert (data.night_outdoor, data.night_outdoor_source) == (0.0, "current")


async def test_a_weather_entity_without_an_hourly_forecast_is_not_asked(
    hass: HomeAssistant, entry, freezer, monkeypatch
) -> None:
    weather = FakeWeather(hass, _forecast(_at(10, 18), [-6.0] * 18), features=1)  # daily only
    await _setup(hass, entry, freezer, _at(10, 18), monkeypatch)
    assert weather.calls == []
    assert entry.runtime_data.data.night_outdoor_source == "current"


async def test_without_the_weather_service_the_current_outdoor_temperature_is_used(
    hass: HomeAssistant, entry, freezer, monkeypatch
) -> None:
    # the entity says it has an hourly forecast, but the weather integration is not loaded
    FakeWeather.add_entity(hass)
    used = await _setup(hass, entry, freezer, _at(10, 18), monkeypatch)
    await _refresh(hass, entry, freezer, _at(10, 18, 30))
    data = entry.runtime_data.data
    assert (data.night_outdoor, data.night_outdoor_source) == (0.0, "current")
    assert used[-1] == 0.0


async def test_without_any_outdoor_temperature_there_is_no_setback(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    hass.states.async_set(WEATHER, "cloudy", {"supported_features": HOURLY})
    await _setup(hass, entry, freezer, _at(10, 18), monkeypatch)
    hass.states.async_remove("sensor.ecl_outdoor")
    await _refresh(hass, entry, freezer, _at(10, 18, 5))
    data = entry.runtime_data.data
    assert (data.night_outdoor, data.night_outdoor_source) == (None, None)
    assert "outdoor_temperature" in data.setback_missing
    assert data.setback_options == []


def test_parse_forecast_keeps_one_value_per_hour_with_a_time_zone() -> None:
    first = _at(10, 21)
    items = [
        *_forecast(first, [-1.0, -2.0]),
        {"datetime": dt_util.as_utc(first).isoformat(), "temperature": -5.0},  # the same hour again: the later wins
        {"datetime": "2026-01-10T23:00:00", "temperature": -3.0},  # no time zone
        {"datetime": dt_util.as_utc(first).isoformat(), "temperature": True},
        {"datetime": dt_util.as_utc(first).isoformat(), "temperature": None},
        "not a dict",
    ]
    assert parse_forecast(items, "°C") == [(dt_util.as_utc(first), -5.0), (dt_util.as_utc(first + timedelta(hours=1)), -2.0)]
    assert parse_forecast(None, "°C") == []
    # in the entity's unit: converted to °C
    assert parse_forecast(items, "°F") == [
        (dt_util.as_utc(first), pytest.approx(-20.556, abs=0.001)),
        (dt_util.as_utc(first + timedelta(hours=1)), pytest.approx(-18.889, abs=0.001)),
    ]
    assert parse_forecast({"forecast": []}, "°C") == []


def test_a_temperature_is_read_in_its_unit() -> None:
    from homeassistant.core import State

    states = {
        "sensor.f": State("sensor.f", "69.8", {"unit_of_measurement": "°F"}),
        "sensor.k": State("sensor.k", "294.15", {"unit_of_measurement": "K"}),
        "sensor.c": State("sensor.c", "21.0", {"unit_of_measurement": "°C"}),
        "sensor.plain": State("sensor.plain", "21.0"),
        "sensor.gone": State("sensor.gone", "unavailable", {"unit_of_measurement": "°F"}),
        "climate.trv": State("climate.trv", "heat", {"temperature": 71.6, "unit_of_measurement": "°C"}),
        # a number in a unit that is no temperature is no temperature (never read as °C)
        "sensor.other": State("sensor.other", "21.0", {"unit_of_measurement": "%"}),
        "sensor.watt": State("sensor.watt", "45", {"unit_of_measurement": "W"}),
        "sensor.coulomb": State("sensor.coulomb", "45", {"unit_of_measurement": "C/s"}),
    }
    get = states.get
    assert _celsius(get, "sensor.f") == pytest.approx(21.0)
    assert _celsius(get, "sensor.k") == pytest.approx(21.0)
    # a value without a temperature unit is taken as °C, as before
    assert _celsius(get, "sensor.c") == _celsius(get, "sensor.plain") == 21.0
    assert _celsius(get, "sensor.other") is None and _celsius(get, "sensor.watt") is None
    assert _celsius(get, "sensor.coulomb") is None
    assert _celsius(get, "sensor.gone") is None and _celsius(get, "sensor.missing") is None and _celsius(get, None) is None
    # an attribute is in the unit given (a climate entity's: the system's), not the state's
    assert _celsius(get, "climate.trv", "temperature", "°F") == pytest.approx(22.0)
    assert _celsius(get, "climate.trv", "temperature", "°C") == 71.6


async def test_a_house_in_fahrenheit_is_read_in_celsius(hass: HomeAssistant, entry) -> None:
    from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

    hass.config.units = US_CUSTOMARY_SYSTEM
    fahrenheit = {"unit_of_measurement": "°F", "device_class": "temperature"}
    hass.states.async_set(SUPPLY, "113.0", fahrenheit)
    hass.states.async_set(RETURN, "86.0", fahrenheit)
    hass.states.async_set(OUTDOOR, "23.0", fahrenheit)
    hass.states.async_set("sensor.living_temperature", "69.8", fahrenheit)
    # a climate entity's temperatures are in the system's unit
    set_climate(hass, "climate.living_trv", 69.8, 71.6)
    set_climate(hass, "climate.bath_trv", 71.6, 75.2)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    snapshot = entry.runtime_data.snapshot(hass.states.get, dt_util.now())
    assert (snapshot.supply, snapshot.return_temperature, snapshot.outdoor) == (
        pytest.approx(45.0),
        pytest.approx(30.0),
        pytest.approx(-5.0),
    )
    (_, living), (_, bath) = snapshot.rooms
    assert (living.temperature, living.setpoint) == (pytest.approx(21.0), pytest.approx(22.0))
    assert (bath.temperature, bath.setpoint) == (pytest.approx(22.0), pytest.approx(24.0))
    # a difference of temperatures is shown in °F too (Home Assistant converts only a temperature
    # by itself), and the dashboard names the unit it is shown in
    cooling = hass.states.get("sensor.degree_dealer_cooling_supply_return")
    assert (float(cooling.state), cooling.attributes["unit_of_measurement"]) == (pytest.approx(27.0), "°F")
    assert hass.states.get(SETBACK).attributes["unit_of_measurement"] == "°F"
    hass.states.async_set(SETBACK, "3.6", {**hass.states.get(SETBACK).attributes, "mode": "advice"})
    text = Template(dd._fill(dd.SETBACK, dd.load_texts("en"), setback=SETBACK, currency="USD"), hass).async_render(parse_result=False)
    assert ": 3.6 °F**" in text


def test_the_unit_of_each_moment_is_remembered() -> None:
    learner = HouseLearner()
    start = _at(10, 12)
    assert learner.unit_at(start, "°F") == "°F"  # none noted: the unit now
    learner.note_unit(start, "°C")
    learner.note_unit(start + timedelta(hours=1), "°C")
    learner.note_unit(start + timedelta(hours=2, minutes=5), "°F", start + timedelta(hours=2))
    assert learner.unit_changes == [[start.isoformat(), "°C"], [(start + timedelta(hours=2)).isoformat(), "°F"]]
    # before the first one noted, that one; from a change on, the new one
    assert [learner.unit_at(start + timedelta(hours=hours), "°F") for hours in (-24, 0, 1, 2, 3)] == ["°C", "°C", "°C", "°F", "°F"]
    assert HouseLearner.from_dict(learner.to_dict()).unit_changes == learner.unit_changes
    # stored by another version: none, or the unit now
    assert HouseLearner.from_dict({"unit_changes": [["x"], [1, "°C"], "°C"]}).unit_changes == []
    assert HouseLearner(unit_changes=[["yesterday", "°C"]]).unit_at(start, "°F") == "°F"
    for hours in range(20):
        learner.note_unit(start + timedelta(hours=3 + hours), ("°C", "°F")[hours % 2])
    assert len(learner.unit_changes) == UNIT_CHANGES_MAX
    # a change not seen as it happened: from when the unit before was last seen (the thermostats
    # set up before this update wrote their states in the new unit already)
    learner = HouseLearner()
    learner.note_unit(start, "°C")
    learner.note_unit(start + timedelta(hours=1), "°C")
    learner.note_unit(start + timedelta(hours=9), "°F")
    assert learner.unit_changes[-1] == [(start + timedelta(hours=1)).isoformat(), "°F"]
    assert HouseLearner.from_dict(learner.to_dict()).unit_seen_at == (start + timedelta(hours=9)).isoformat()
    # last seen stored by another version: from now
    learner = HouseLearner(unit_changes=[[start.isoformat(), "°C"]], unit_seen_at="yesterday")
    learner.note_unit(start + timedelta(hours=9), "°F")
    assert learner.unit_changes[-1] == [(start + timedelta(hours=9)).isoformat(), "°F"]


async def test_a_thermostat_is_read_in_the_unit_of_when_it_wrote_its_state(hass: HomeAssistant, entry, freezer) -> None:
    from homeassistant.const import EVENT_CORE_CONFIG_UPDATE
    from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

    freezer.move_to(_at(10, 12))
    set_plant(hass)
    set_climate(hass, "climate.living_trv", 21.0, 22.0)
    set_climate(hass, "climate.bath_trv", 22.0, 24.0)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    # the house goes over to °F: noted as it changes, before the next update
    freezer.move_to(_at(10, 12, 2))
    hass.config.units = US_CUSTOMARY_SYSTEM
    hass.bus.async_fire(EVENT_CORE_CONFIG_UPDATE, {"unit_system": "us_customary"})
    await hass.async_block_till_done()
    freezer.move_to(_at(10, 12, 3))
    # the bath thermostat wrote its state again (in °F), the living room's is still the one of before
    set_climate(hass, "climate.bath_trv", 71.6, 77.0)
    (_, living), (_, bath) = coordinator.snapshot(hass.states.get, dt_util.now()).rooms
    assert living.setpoint == pytest.approx(22.0)
    assert (bath.temperature, bath.setpoint) == (pytest.approx(22.0), pytest.approx(25.0))
    # a replay of the history reads the old states in the unit they were written in too
    at, unit = coordinator.learner.unit_changes[-1]
    assert (datetime.fromisoformat(at), type(unit), unit) == (_at(10, 12, 2), str, "°F")


async def test_a_unit_system_changed_unseen_counts_from_when_the_unit_before_was_seen(hass: HomeAssistant, entry, freezer) -> None:
    """A unit system set in YAML and a restart: the thermostats write their states in the new unit
    before Degree Dealer's first update after it."""
    from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

    freezer.move_to(_at(10, 12))
    set_plant(hass)
    set_climate(hass, "climate.living_trv", 21.0, 22.0)
    set_climate(hass, "climate.bath_trv", 22.0, 24.0)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    freezer.move_to(_at(10, 12, 5))
    hass.config.units = US_CUSTOMARY_SYSTEM
    set_climate(hass, "climate.living_trv", 69.8, 71.6)
    set_climate(hass, "climate.bath_trv", 71.6, 75.2)
    freezer.move_to(_at(10, 12, 10))
    await coordinator.async_refresh()
    (_, living), (_, bath) = coordinator.snapshot(hass.states.get, dt_util.now()).rooms
    assert (living.setpoint, bath.setpoint) == (pytest.approx(22.0), pytest.approx(24.0))


async def test_a_difference_of_temperatures_follows_the_unit_system(hass: HomeAssistant, entry) -> None:
    from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM

    from custom_components.degree_dealer.sensor import SENSORS, DegreeDealerSensor

    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    sensors = {description.key: DegreeDealerSensor(entry.runtime_data, description) for description in SENSORS}
    # Home Assistant asks again when it updates the units of a changed unit system
    hass.config.units = US_CUSTOMARY_SYSTEM
    assert sensors["night_setback"].suggested_unit_of_measurement == "°F"
    assert sensors["indoor_temperature"].suggested_unit_of_measurement is None
    hass.config.units = METRIC_SYSTEM
    assert sensors["night_setback"].suggested_unit_of_measurement is None
    # end to end: Home Assistant's update of the units after the unit system changed
    from homeassistant.components.sensor import async_update_suggested_units

    hass.config.units = US_CUSTOMARY_SYSTEM
    async_update_suggested_units(hass)
    await hass.async_block_till_done()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.degree_dealer_cooling_supply_return").attributes["unit_of_measurement"] == "°F"


@pytest.mark.parametrize(
    ("unit", "shown"),
    [
        ("°F", ["| Comfort temperature | 69.8 °F |", "| Outdoor temperature | 23.0 °F (", "| Model's best | 3.6 °F |", "1.8 °F: 2/3",
                "| Return rise | 6.3 °F (", "2026-01-09: 3.6 °F, Lowest temperature 66.2 °F,", "± 0.4 °F, ± 1.8 °F·h;", "2.7 °F, ± 0.9 °F (4",
                "| 3.6 °F | 1.0 kWh", "(104.0 °F → 113.0 °F)"]),
        ("K", ["| Comfort temperature | 21.0 °C |", "| Outdoor temperature | -5.0 °C (", "| Model's best | 2.0 K |", "1 K: 2/3",
               "| Return rise | 3.5 K (", "2026-01-09: 2.0 K, Lowest temperature 19.0 °C,", "± 0.2 K, ± 1.0 K·h;", "1.5 K, ± 0.5 K (4",
               "| 2.0 K | 1.0 kWh", "(40.0 °C → 45.0 °C)"]),
    ],
)
async def test_the_setback_and_the_advice_are_shown_in_the_unit_of_their_sensors(hass: HomeAssistant, unit: str, shown: list[str]) -> None:
    """The night setback's attributes are in K and °C: shown in °F where the setback is."""
    fahrenheit = unit == "°F"
    hass.states.async_set(
        SETBACK,
        "3.6" if fahrenheit else "2.0",
        {
            "unit_of_measurement": unit,
            "mode": "advice",
            "comfort_temperature": 21.0,
            "outdoor_temperature": -5.0,
            "outdoor_source": "current",
            "model_best": 2.0,
            "test_nights": {"1": 2},
            "test_nights_wanted": 3,
            "return_rise": 3.5,
            "last_night": {"date": "2026-01-09", "depth": 2.0, "lowest": 19.0, "comfort_reached": True, "return_rise": None, "valid": True},
            "model_check": {"drop": {"predicted": 2.0, "measured": 1.5, "mean_abs_error": 0.5, "nights": 4}, "two_stage": {"drop_error": 0.2, "kelvin_hours_error": 1.0, "single_drop_error": 0.3,
                                          "single_kelvin_hours_error": 1.5, "distinct_nights": 3, "nights": 4}},
            "options": [{"depth": 2.0, "saving_kwh": 1.0, "saving_cost": 1.0, "penalty_cost": 0.0, "net": 1.0}],
        },
    )
    advice = "sensor.degree_dealer_recommended_supply_temperature"
    hass.states.async_set(advice, "113.0" if fahrenheit else "45.0", {
        "unit_of_measurement": "°F" if fahrenheit else "°C", "action": "raise", "current": 40.0, "reason": "rooms_starved", "key_room": "Living room", "key_demand": 80,
    })
    texts = dd.load_texts("en")
    text = Template(dd._fill(dd.SETBACK, texts, setback=SETBACK, currency="USD"), hass).async_render(parse_result=False)
    text += Template(dd._fill(dd.ADVICE, texts, advice=advice, mode="supply"), hass).async_render(parse_result=False)
    for part in shown:
        assert part in text, part


@pytest.mark.parametrize("unit", ["°F", "K"])
async def test_a_value_the_setback_does_not_have_is_shown_as_none(hass: HomeAssistant, unit: str) -> None:
    hass.states.async_set(
        SETBACK, "1.0", {"unit_of_measurement": unit, "mode": "advice", "comfort_temperature": None, "model_best": None,
                         "last_night": {"date": "2026-01-09", "comfort_reached": None, "valid": True}},
    )
    text = Template(dd._fill(dd.SETBACK, dd.load_texts("en"), setback=SETBACK, currency="USD"), hass).async_render(parse_result=False)
    assert "| Comfort temperature | - |" in text and "| Model's best | - |" in text
    assert "2026-01-09: -, Lowest temperature -," in text


async def test_a_difference_of_temperatures_stays_in_kelvin_in_a_house_in_celsius(hass: HomeAssistant, entry) -> None:
    set_plant(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.degree_dealer_cooling_supply_return").attributes["unit_of_measurement"] == "K"
    assert hass.states.get(SETBACK).attributes["unit_of_measurement"] == "K"
