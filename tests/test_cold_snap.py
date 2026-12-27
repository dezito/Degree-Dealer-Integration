"""Cold snap: a cold spell holds the night's setback back and keeps the away periods within it (cold.py)."""
from __future__ import annotations

from datetime import datetime, timedelta

from homeassistant.core import HomeAssistant
from homeassistant.helpers.template import Template
from homeassistant.util import dt as dt_util

from custom_components.degree_dealer import dashboard as dd
from custom_components.degree_dealer.cold import COLD_HYSTERESIS, cold_spell, coldest_forecast
from custom_components.degree_dealer.const import (
    CONF_COLD_SNAP,
    CONF_COLD_SNAP_SETBACK,
    CONF_COLD_SNAP_TEMPERATURE,
    CONF_NIGHT_END,
    CONF_NIGHT_START,
    CONF_WEATHER,
)
from custom_components.degree_dealer.control import RoomControl, note_manual, plan_room
from custom_components.degree_dealer.coordinator import FORECAST_MAX_AGE
from custom_components.degree_dealer.weekly import Level

from .conftest import OUTDOOR, set_climate, set_plant
from .test_forecast import HOURLY, WEATHER, FakeWeather, _forecast

SETBACK = "sensor.degree_dealer_night_setback"
SWITCH = "switch.degree_dealer_try_setbacks"
COLD_SWITCH = "switch.degree_dealer_cold_snap"


def _at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 1, day, hour, minute, tzinfo=dt_util.get_default_time_zone())


# -- pure logic ----------------------------------------------------------------------------


def test_the_coldest_forecast_is_for_the_next_24_hours_from_this_hour() -> None:
    now = _at(10, 12, 40)
    start = _at(10, 12)
    forecast = [(start + timedelta(hours=index), value) for index, value in enumerate([3.0, -2.0, -9.0, 1.0])]
    # the hours after 24 hours are not looked at, nor the hours before the current one
    forecast += [(start + timedelta(hours=30), -20.0), (start - timedelta(hours=1), -30.0)]
    assert coldest_forecast(forecast, now) == -9.0
    assert coldest_forecast([], now) is None
    assert coldest_forecast([(start + timedelta(hours=25), -20.0)], now) is None


def test_a_cold_spell_is_on_at_the_limit_and_off_only_past_the_hysteresis() -> None:
    assert cold_spell(False, -8.0, (None, None)) is False  # no reading: not on
    assert cold_spell(False, -8.0, (-8.0, None)) is True
    assert cold_spell(False, -8.0, (-7.5, None)) is False
    # on: it stays on until the coldest reading is a hysteresis above the limit
    assert cold_spell(True, -8.0, (-8.0 + COLD_HYSTERESIS - 0.1, None)) is True
    assert cold_spell(True, -8.0, (-8.0 + COLD_HYSTERESIS + 0.1, None)) is False
    # the forecast or the outdoor temperature alone is enough
    assert cold_spell(False, -8.0, (None, -9.0)) is True
    assert cold_spell(False, -8.0, (-12.0, 5.0)) is True


def _room() -> RoomControl:
    return RoomControl(offset=0.0)


def test_a_cold_spell_keeps_an_away_period_within_the_setback_of_the_day() -> None:
    now = _at(10, 9)
    room = _room()
    away = Level(True, 16.0, 21.0)  # an away period: 16 °C, the day temperature 21 °C
    plain = plan_room(room, now, away, None, None, "", None, 16.0)
    assert (plain.target, plain.reason) == (16.0, "away_period")
    cold = plan_room(room, now, away, None, None, "", None, 16.0, cold=1.0)
    assert (cold.target, cold.reason) == (20.0, "cold_snap")
    # the presence away is held the same way, and a holiday is not (the controller passes no floor)
    presence = plan_room(room, now, Level(False, 21.0, 21.0), None, 16.0, "away", None, 16.0, cold=1.0)
    assert (presence.target, presence.reason) == (20.0, "cold_snap")
    holiday = plan_room(room, now, Level(False, 21.0, 21.0), None, 16.0, "holiday", None, 16.0)
    assert (holiday.target, holiday.reason) == (16.0, "holiday")


def test_without_a_cold_spell_the_plan_is_as_before() -> None:
    now = _at(10, 9)
    room = _room()
    away = Level(True, 16.0, 21.0)
    assert plan_room(room, now, away, None, None, "", None, 16.0, cold=None) == plan_room(room, now, away, None, None, "", None, 16.0)
    # a target already at or above the cold floor is not changed, and gets no reason of its own
    day = plan_room(room, now, Level(False, 21.0, 21.0), None, None, "", None, 16.0, cold=1.0)
    assert (day.target, day.reason) == (21.0, "day")


def test_a_change_by_hand_in_a_cold_spell_is_kept_like_one_in_an_away_period() -> None:
    room = _room()
    note_manual(room, _at(10, 9), 19.0, "cold_snap")
    assert room.manual == []  # the same as away: somebody is not home as planned


# -- the coordinator ----------------------------------------------------------------------

# the night of the advice test (test_night_plan.test_advice_is_the_best_depth_within_the_cap)
async def _learnt_house(hass: HomeAssistant, entry, freezer, when: datetime, options: dict) -> None:
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_NIGHT_START: "21:00:00", CONF_NIGHT_END: "07:00:00", "manual_heat_loss_coefficient": 200.0, **options}
    )
    freezer.move_to(when)
    set_plant(hass, outdoor=0)
    set_climate(hass, "climate.living_trv", 22.0, 22.0, "idle")
    set_climate(hass, "climate.bath_trv", 22.0, 22.0, "idle")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    for room in coordinator.learner.rooms.values():
        room.time_constant = 30.0
    # three recent nights measured the heat-up rate, two nights at 1.5 K left the house cold: 1 K is the cap
    coordinator.learner.nights = [
        {"start": _at(day, 21).isoformat(), "end": _at(day + 1, 7).isoformat(), "depth": 1.0, "valid": True,
         "comfort_reached": True, "heat_up_rate": 1.0}
        for day in (5, 6, 7)
    ] + [
        {"start": _at(day, 21).isoformat(), "depth": 1.5, "valid": True, "comfort_reached": False} for day in (8, 9)
    ]


async def _refresh(hass: HomeAssistant, entry, freezer, when: datetime) -> None:
    freezer.move_to(when)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


async def _switch(hass: HomeAssistant, entity_id: str, on: bool) -> None:
    await hass.services.async_call("switch", "turn_on" if on else "turn_off", {"entity_id": entity_id}, blocking=True)
    await hass.async_block_till_done()


COLD = {CONF_COLD_SNAP: True, CONF_COLD_SNAP_TEMPERATURE: 2.0, CONF_COLD_SNAP_SETBACK: 0.5}


async def test_off_the_option_changes_nothing(hass: HomeAssistant, entry, freezer) -> None:
    await _learnt_house(hass, entry, freezer, _at(10, 18), {CONF_COLD_SNAP_TEMPERATURE: 2.0})
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    data = entry.runtime_data.data
    assert data.cold_setback is None
    plan = entry.runtime_data.learner.night_plan
    assert plan is not None and plan["depth"] == 1.0 and plan["mode"] == "advice"
    assert plan["cap_reason"] is None
    assert hass.states.get(SETBACK).attributes["cap_reason"] is None


async def test_a_cold_spell_limits_the_night_and_says_so(hass: HomeAssistant, entry, freezer) -> None:
    await _learnt_house(hass, entry, freezer, _at(10, 18), COLD)
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    assert entry.runtime_data.data.cold_setback == 0.5
    plan = entry.runtime_data.learner.night_plan
    # the model would go deeper (1 K cap from the comfort), the cold spell holds it to 0.5 K
    assert plan["depth"] <= 0.5 and plan["cap_reason"] == "cold_snap" and plan["cold_setback"] == 0.5
    assert entry.runtime_data.data.model_best > 1.0
    state = hass.states.get(SETBACK)
    assert state.attributes["cap_reason"] == "cold_snap" and state.attributes["cold_setback"] == 0.5


async def test_a_setback_of_zero_keeps_the_night_at_the_day_temperature(hass: HomeAssistant, entry, freezer) -> None:
    await _learnt_house(hass, entry, freezer, _at(10, 18), {**COLD, CONF_COLD_SNAP_SETBACK: 0.0})
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    plan = entry.runtime_data.learner.night_plan
    assert plan["depth"] == 0.0 and plan["cap_reason"] == "cold_snap"


async def test_mild_weather_is_no_cold_spell(hass: HomeAssistant, entry, freezer) -> None:
    await _learnt_house(hass, entry, freezer, _at(10, 18), {**COLD, CONF_COLD_SNAP_TEMPERATURE: -8.0})
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    assert entry.runtime_data.data.cold_setback is None
    plan = entry.runtime_data.learner.night_plan
    assert plan["depth"] == 1.0 and plan["cap_reason"] is None


async def test_without_any_outdoor_temperature_or_forecast_there_is_no_cold_spell(hass: HomeAssistant, entry, freezer) -> None:
    await _learnt_house(hass, entry, freezer, _at(10, 18), COLD)
    hass.states.async_remove(OUTDOOR)
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    assert entry.runtime_data.data.cold_setback is None


async def test_a_stale_forecast_is_not_used(hass: HomeAssistant, entry, freezer) -> None:
    await _learnt_house(hass, entry, freezer, _at(10, 18), {**COLD, CONF_COLD_SNAP_TEMPERATURE: -8.0, CONF_WEATHER: WEATHER})
    # a cold forecast for the coming day, the outdoor temperature mild
    weather = FakeWeather(hass, _forecast(_at(10, 19), [-12.0] * 24), features=HOURLY)
    set_plant(hass, outdoor=5)
    await _refresh(hass, entry, freezer, _at(10, 18, 30))
    assert entry.runtime_data.data.cold_setback == 0.5
    # the weather provider fails from now on: the forecast is kept until it is too old
    weather.fail = True
    await _refresh(hass, entry, freezer, _at(10, 18, 30) + FORECAST_MAX_AGE - timedelta(minutes=30))
    assert entry.runtime_data.data.cold_setback == 0.5
    await _refresh(hass, entry, freezer, _at(10, 18, 30) + FORECAST_MAX_AGE + timedelta(minutes=30))
    assert entry.runtime_data.data.cold_setback is None


async def test_the_spell_does_not_flicker_with_the_outdoor_temperature(hass: HomeAssistant, entry, freezer) -> None:
    await _learnt_house(hass, entry, freezer, _at(10, 18), {**COLD, CONF_COLD_SNAP_TEMPERATURE: -8.0})
    seen = []
    for minute, outdoor in enumerate((-8.0, -7.5, -6.9, -7.5, -7.0, -8.5, -7.9, -6.9), start=1):
        set_plant(hass, outdoor=outdoor)
        await _refresh(hass, entry, freezer, _at(10, 18, minute))
        seen.append(entry.runtime_data.data.cold_setback)
    # on at the limit; kept through -7.5 and -7.0; off at -6.9; not back on until the limit again
    assert seen == [0.5, 0.5, None, None, None, 0.5, 0.5, None]


async def test_a_night_that_is_running_keeps_its_depth(hass: HomeAssistant, entry, freezer) -> None:
    await _learnt_house(hass, entry, freezer, _at(10, 18), COLD)
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    plan = dict(entry.runtime_data.learner.night_plan)
    # the weather turns mild during the night: the night's depth is kept
    set_plant(hass, outdoor=10)
    await _refresh(hass, entry, freezer, _at(10, 23))
    assert entry.runtime_data.data.cold_setback is None
    assert entry.runtime_data.learner.night_plan == plan


async def test_a_restart_in_a_cold_spell_is_cold_again(hass: HomeAssistant, entry, freezer) -> None:
    await _learnt_house(hass, entry, freezer, _at(10, 18), COLD)
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await _refresh(hass, entry, freezer, _at(10, 20, 45))
    assert entry.runtime_data.data.cold_setback == 0.5


async def test_a_test_depth_is_only_tried_within_the_cold_spell(hass: HomeAssistant, entry, freezer) -> None:
    await _learnt_house(hass, entry, freezer, _at(10, 18), {**COLD, CONF_COLD_SNAP_SETBACK: 1.0})
    coordinator = entry.runtime_data
    coordinator.learner.nights = []
    await _switch(hass, SWITCH, True)
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    plan = coordinator.learner.night_plan
    # the shallowest test depth is within the cold spell: it is tried and recorded as the test it is
    assert plan["mode"] == "test" and plan["depth"] == 1.0

    # a cold spell of 0.5 K allows no test depth: the night is not recorded as a test
    coordinator.learner.night_plan = None
    coordinator.learner.nights = []
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_COLD_SNAP_SETBACK: 0.5})
    await hass.async_block_till_done()
    await _refresh(hass, entry, freezer, _at(10, 20, 40))
    plan = coordinator.learner.night_plan
    assert plan["mode"] != "test" and plan["depth"] <= 0.5


async def test_the_switch_and_the_numbers_are_settings(hass: HomeAssistant, entry, freezer) -> None:
    await _learnt_house(hass, entry, freezer, _at(10, 18), {})
    await _switch(hass, COLD_SWITCH, True)
    assert entry.options[CONF_COLD_SNAP] is True
    assert hass.states.get(COLD_SWITCH).state == "on"
    await _switch(hass, COLD_SWITCH, False)
    assert entry.options[CONF_COLD_SNAP] is False


async def test_the_explanation_names_the_cold_spell_when_it_limits_the_night(hass: HomeAssistant) -> None:
    attributes = {"unit_of_measurement": "K", "mode": "advice", "missing": [], "cap_reason": "cold_snap", "cold_setback": 0.5}
    hass.states.async_set("sensor.test_setback", "0.5", attributes)
    texts = dd.load_texts("en")
    text = dd._fill(dd.SETBACK, texts, setback="sensor.test_setback", currency="DKK")
    rendered = Template(text, hass).async_render(parse_result=False)
    assert texts["setback_cold_snap"] + " 0.5 K" in rendered
    # without the cold spell as the cap, nothing is said about it
    hass.states.async_set("sensor.test_setback", "0.5", {**attributes, "cap_reason": None})
    rendered = Template(text, hass).async_render(parse_result=False)
    assert texts["setback_cold_snap"] not in rendered
