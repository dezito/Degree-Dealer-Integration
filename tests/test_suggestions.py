"""Suggestions (suggestions.py): when each is shown, the counters behind them, the sensor and the dashboard."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
import json
import re
from zoneinfo import ZoneInfo

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.template import Template
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.degree_dealer import comfort, dashboard as dd, suggestions
from custom_components.degree_dealer.const import (
    CONF_DAY_TEMPERATURE,
    CONF_HEAT_PRICE,
    CONF_MANUAL_UA,
    CONF_NIGHT_END,
    CONF_NIGHT_START,
    CONF_ROOMS,
    CONF_SUMMER_STOP,
    CONF_SUMMER_TEMPERATURE,
    ROOM_CONTROL,
    ROOM_TEMPERATURES,
    ROOM_VALVES,
)
from custom_components.degree_dealer.diagnostics import async_get_config_entry_diagnostics
from custom_components.degree_dealer.learning import HouseLearner
from custom_components.degree_dealer.weekly import HousePlan

from .conftest import set_climate, set_plant

TZ = ZoneInfo("Europe/Copenhagen")
START = datetime(2026, 1, 10, 12, 0, tzinfo=TZ)
STEP = timedelta(minutes=5)
TODAY = date(2026, 1, 20)


def _plan(day: float = 23.0, starts: time = time(21), ends: time = time(7), periods: list[list[int]] | None = None) -> HousePlan:
    return HousePlan((starts,) * 7, (ends,) * 7, (day,) * 7, (18.0,) * 7, (17.0,) * 7, tuple(list(periods or []) for _ in range(7)))


def _day(when: date, **values: float) -> dict:
    return {"date": when.isoformat(), "ok": 0.0, "cold": 0.0, "warm": 0.0, **values}


def _track(
    store: dict,
    moment: datetime,
    temperature: float,
    *,
    demand: float = 0.0,
    spread: float | None = None,
    window: bool = False,
    heated_elsewhere: bool = True,
    spread_ids: list[str] | None = None,
) -> None:
    comfort.track(
        store,
        moment,
        temperature,
        21.0,
        0.3,
        window=window,
        extra=False,
        heating_off=False,
        outdoor=0.0,
        demand=demand,
        tau=None,
        spread=spread,
        spread_ids=spread_ids,
        heated_elsewhere=heated_elsewhere,
    )


# -- the day's degree ---------------------------------------------------------------------------------


def test_the_plans_day_hours() -> None:
    assert suggestions.day_hours_per_week(_plan()) == pytest.approx(7 * 14)
    # an away period 08:00-16:00 is not day temperature
    assert suggestions.day_hours_per_week(_plan(periods=[[8 * 60, 16 * 60]])) == pytest.approx(7 * 6)
    # a night that starts after midnight: the evening until then is day
    assert suggestions.day_hours_per_week(_plan(starts=time(0, 30), ends=time(6, 30))) == pytest.approx(7 * 18)


def test_the_day_hours_of_each_weekday_with_nights_before_and_after_midnight() -> None:
    # Monday-Thursday nights 22:00-06:00, Friday's from 00:30 and Saturday's from 01:00 (after midnight), Sunday's
    # from 21:00; the weekend mornings end at 08:00
    starts = (time(22),) * 4 + (time(0, 30), time(1), time(21))
    ends = (time(6),) * 5 + (time(8), time(8))
    plan = HousePlan(starts, ends, (23.0,) * 7, (18.0,) * 7, (17.0,) * 7, tuple([] for _ in range(7)))
    # Friday until Saturday 00:30, Saturday from 08:00 until Sunday 01:00, Sunday from 08:00 until 21:00
    assert suggestions.day_hours(plan) == pytest.approx([16.0, 16.0, 16.0, 16.0, 18.5, 17.0, 13.0])


def test_one_degree_less_in_the_day_the_real_house() -> None:
    item = suggestions.day_degree(130.6, _plan(), 0.75, summer=False, applied=True, heating=True)
    assert item == {
        "kind": "day_degree",
        "temperature": 23.0,
        "days": 7,
        "hours_per_day": 14.0,
        "ua": 130.6,
        "kwh_month": 55,
        "cost_month": 41,
    }


def test_one_degree_less_only_on_the_days_at_22_or_more() -> None:
    # only Saturday (23) and Sunday (22) are warm: their day hours (14 each) as a mean over the week's 7 days
    plan = HousePlan((time(21),) * 7, (time(7),) * 7, (21.0,) * 5 + (23.0, 22.0), (18.0,) * 7, (17.0,) * 7, tuple([] for _ in range(7)))
    item = suggestions.day_degree(130.6, plan, 0.75, summer=False, applied=True, heating=True)
    assert item is not None
    assert (item["temperature"], item["days"], item["hours_per_day"]) == (23.0, 2, 4.0)
    assert item["kwh_month"] == round(130.6 * 28 / 7 * 30 / 1000)  # 16, not the 55 of the whole week
    # a warm day that is away all day has no day hours to save on: only Sunday at 22 °C is left
    periods = tuple([] for _ in range(5)) + ([[0, 24 * 60]], [])
    item = suggestions.day_degree(
        130.6, HousePlan(plan.starts, plan.ends, plan.day, plan.night, plan.away, periods), 0.75, summer=False, applied=True, heating=True
    )
    assert item is not None and (item["temperature"], item["days"], item["hours_per_day"]) == (22.0, 1, 2.0)


def test_one_degree_less_from_22_only() -> None:
    assert suggestions.day_degree(130.6, _plan(day=22.0), 0.75, summer=False, applied=True, heating=True) is not None
    assert suggestions.day_degree(130.6, _plan(day=21.9), 0.75, summer=False, applied=True, heating=True) is None


@pytest.mark.parametrize(
    ("ua", "summer", "applied", "heating"),
    [
        (None, False, True, True),
        (0.0, False, True, True),
        (float("nan"), False, True, True),
        (130.6, True, True, True),
        (130.6, False, False, True),
        (130.6, False, True, False),
    ],
)
def test_no_day_degree_without_a_coefficient_in_the_summer_stop_without_control_or_outside_the_heating_season(
    ua, summer, applied, heating
) -> None:  # type: ignore[no-untyped-def]
    assert suggestions.day_degree(ua, _plan(), 0.75, summer=summer, applied=applied, heating=heating) is None


@pytest.mark.parametrize("price", [None, 0.0, -1.0, float("nan")])
def test_without_a_known_price_only_the_heat(price) -> None:  # type: ignore[no-untyped-def]
    item = suggestions.day_degree(130.6, _plan(), price, summer=False, applied=True, heating=True)
    assert item is not None and item["kwh_month"] == 55 and item["cost_month"] is None


def test_an_amount_that_rounds_to_nothing_is_not_shown() -> None:
    # 55 kWh at 0.005 a kWh: 0.28
    item = suggestions.day_degree(130.6, _plan(), 0.005, summer=False, applied=True, heating=True)
    assert item is not None and item["kwh_month"] == 55 and item["cost_month"] is None


def test_no_day_degree_without_day_hours() -> None:
    # away the whole day
    assert suggestions.day_degree(130.6, _plan(periods=[[0, 24 * 60]]), 0.75, summer=False, applied=True, heating=True) is None


def test_no_day_degree_below_1_kwh_a_month() -> None:
    # 2 W/K x 14 h x 30 / 1000 = 0.84 kWh: rounds to 1; 1 W/K: 0.42 kWh rounds to 0
    assert suggestions.day_degree(2.0, _plan(), 0.75, summer=False, applied=True, heating=True)["kwh_month"] == 1
    assert suggestions.day_degree(1.0, _plan(), 0.75, summer=False, applied=True, heating=True) is None


def _outdoor(*values: float | None, since: date = TODAY - timedelta(days=1), samples: int = 288) -> list[dict]:
    """Learnt days back from since (yesterday: today is not learnt yet), whole days unless samples says otherwise."""
    return [
        {"date": (since - timedelta(days=index)).isoformat(), "samples": 288, "indoor": 22.0, "outdoor": value, "outdoor_samples": samples}
        for index, value in enumerate(values)
    ]


def test_the_heating_season_is_the_last_weeks_mean_outdoor_temperature_below_the_summer_stop() -> None:
    assert suggestions.heating_needed(_outdoor(10.0, 12.0, 14.0), TODAY, 17.0)
    assert not suggestions.heating_needed(_outdoor(16.0, 18.0, 20.0), TODAY, 17.0)
    assert not suggestions.heating_needed(_outdoor(17.0, 17.0, 17.0), TODAY, 17.0)
    # the days without an outdoor temperature are not counted, nor those before the last 7 days
    assert suggestions.heating_needed(_outdoor(5.0, None, 5.0, 5.0), TODAY, 17.0)
    assert not suggestions.heating_needed(_outdoor(5.0, None, 5.0), TODAY, 17.0)
    # the 7 days before today: 6, 7 and 8 days ago are only two of them; 5, 6 and 7 days ago are three
    assert not suggestions.heating_needed(_outdoor(5.0, 5.0, 5.0, since=TODAY - timedelta(days=6)), TODAY, 17.0)
    assert suggestions.heating_needed(_outdoor(5.0, 5.0, 5.0, since=TODAY - timedelta(days=5)), TODAY, 17.0)
    # today is not counted: today, yesterday and the day before are only two
    assert not suggestions.heating_needed(_outdoor(5.0, 5.0, 5.0, since=TODAY), TODAY, 17.0)
    # the outdoor mean of part of a day (the weather entity stopped) is not the day's
    assert not suggestions.heating_needed(_outdoor(5.0, 5.0, 5.0, samples=100), TODAY, 17.0)


@pytest.mark.parametrize(
    ("days", "limit"),
    [
        ([], 17.0),
        (_outdoor(5.0, 5.0), 17.0),
        (_outdoor(5.0, "cold", float("nan")), 17.0),
        ([{"outdoor": 5.0}, "day", {"date": 3, "outdoor": 5.0}, *_outdoor(5.0, 5.0)], 17.0),
        (_outdoor(5.0, 5.0, 5.0), None),
        (_outdoor(5.0, 5.0, 5.0), float("nan")),
    ],
)
def test_no_heating_season_without_the_data(days, limit) -> None:  # type: ignore[no-untyped-def]
    assert suggestions.heating_needed(days, TODAY, limit) is False


# -- a room too warm with its radiator closed -----------------------------------------------------------


def test_warm_with_the_valve_closed_from_30_percent() -> None:
    days = [_day(TODAY, ok=9.0, warm=16.0, warm_idle=16.0)]  # 64 %
    item = suggestions.warm_idle("utility", "Utility", days, TODAY)
    assert item == {"kind": "warm_idle", "area_id": "utility", "room": "Utility", "share": 64, "hours": 25.0}
    assert suggestions.warm_idle("utility", "Utility", [_day(TODAY, ok=71.0, warm=29.0, warm_idle=29.0)], TODAY) is None
    assert suggestions.warm_idle("utility", "Utility", [_day(TODAY, ok=70.0, warm=30.0, warm_idle=30.0)], TODAY) is not None


def test_warm_with_the_valve_closed_needs_counted_hours_of_the_last_week() -> None:
    assert suggestions.warm_idle("utility", "Utility", [_day(TODAY, warm=11.9, warm_idle=11.9)], TODAY) is None
    # the days before the last 7 are not counted
    old = [_day(TODAY - timedelta(days=7), warm=50.0, warm_idle=50.0)]
    assert suggestions.warm_idle("utility", "Utility", old, TODAY) is None
    # a day stored before the counter existed counts no hours warm with the valve closed
    assert suggestions.warm_idle("utility", "Utility", [{"date": TODAY.isoformat(), "ok": 0.0, "cold": 0.0, "warm": 40.0}], TODAY) is None


# -- a room whose sensors disagree --------------------------------------------------------------------------


SENSORS = ["sensor.air", "sensor.trv"]


def test_sensors_that_disagree() -> None:
    days = [_day(TODAY, spread_kh=4.6 * 20, spread_h=20.0)]
    item = suggestions.sensor_spread("living", "Living", days, TODAY, SENSORS)
    assert item == {"kind": "sensor_spread", "area_id": "living", "room": "Living", "spread": 4.6, "hours": 20.0, "entity_ids": SENSORS}


def test_sensors_that_disagree_from_2_5_k_and_12_hours() -> None:
    assert suggestions.sensor_spread("living", "Living", [_day(TODAY, spread_kh=2.4 * 20, spread_h=20.0)], TODAY, SENSORS) is None
    assert suggestions.sensor_spread("living", "Living", [_day(TODAY, spread_kh=2.5 * 20, spread_h=20.0)], TODAY, SENSORS) is not None
    assert suggestions.sensor_spread("living", "Living", [_day(TODAY, spread_kh=5.0 * 11.9, spread_h=11.9)], TODAY, SENSORS) is None
    # no record of the spread at all (an older day)
    assert suggestions.sensor_spread("living", "Living", [_day(TODAY)], TODAY, SENSORS) is None


def test_sensors_that_disagree_gone_once_one_is_removed() -> None:
    days = [_day(TODAY, spread_kh=4.6 * 20, spread_h=20.0)]
    assert suggestions.sensor_spread("living", "Living", days, TODAY, SENSORS[:1]) is None


def test_the_list_has_the_house_first_then_each_room() -> None:
    rooms = [
        ("utility", "Utility", [_day(TODAY, ok=9.0, warm=16.0, warm_idle=16.0, spread_kh=92.0, spread_h=20.0)], SENSORS),
        ("living", "Living", [_day(TODAY, ok=30.0)], ["sensor.living"]),
    ]
    found = suggestions.build(130.6, _plan(), 0.75, False, True, True, rooms, TODAY)
    assert [(item["kind"], item.get("area_id")) for item in found] == [("day_degree", None), ("warm_idle", "utility"), ("sensor_spread", "utility")]
    assert suggestions.build(None, _plan(day=21.0), 0.75, False, True, True, rooms[1:], TODAY) == []
    # outside the heating season only the rooms' suggestions
    found = suggestions.build(130.6, _plan(), 0.75, False, True, False, rooms, TODAY)
    assert [item["kind"] for item in found] == ["warm_idle", "sensor_spread"]


# -- the counters in comfort.py ------------------------------------------------------------------------------


def test_warm_with_the_valve_closed_is_counted_as_the_warm_hours() -> None:
    store = comfort.new_store()
    # warm with the valve closed, warm with it open, then ok: only the first interval is warm with it closed
    _track(store, START, 23.0, demand=0.0)
    _track(store, START + STEP, 23.0, demand=40.0)
    _track(store, START + 2 * STEP, 21.0, demand=1.0)
    _track(store, START + 3 * STEP, 21.0, demand=0.0)
    day = store["days"][0]
    assert day["warm"] == pytest.approx(2 * 5 / 60) and day["warm_idle"] == pytest.approx(5 / 60)
    # a valve that is not known is not closed
    store = comfort.new_store()
    comfort.track(store, START, 23.0, 21.0, 0.3, window=False, extra=False, heating_off=False, outdoor=0.0, demand=None, tau=None)
    comfort.track(store, START + STEP, 23.0, 21.0, 0.3, window=False, extra=False, heating_off=False, outdoor=0.0, demand=None, tau=None)
    assert store["days"][0]["warm"] > 0 and store["days"][0]["warm_idle"] == 0


def test_warm_with_the_valve_closed_only_while_another_room_is_heated() -> None:
    # no other room heated: the warmth is not from the heating pipes, the interval is warm only
    store = comfort.new_store()
    _track(store, START, 23.0, demand=0.0, heated_elsewhere=False)
    _track(store, START + STEP, 23.0, demand=0.0, heated_elsewhere=True)
    _track(store, START + 2 * STEP, 23.0, demand=0.0, heated_elsewhere=True)
    day = store["days"][0]
    # the first interval counts the state of its first sample (nothing heated elsewhere), the second counts
    assert day["warm"] == pytest.approx(2 * 5 / 60) and day["warm_idle"] == pytest.approx(5 / 60)


def test_the_sensors_spread_is_counted_over_time_without_an_open_window() -> None:
    store = comfort.new_store()
    _track(store, START, 21.0, spread=4.0)
    _track(store, START + STEP, 21.0, spread=2.0)
    _track(store, START + 2 * STEP, 21.0, spread=6.0, window=True)  # not counted: an open window
    _track(store, START + 3 * STEP, 21.0, spread=None)  # one sensor answers
    _track(store, START + 4 * STEP, 21.0, spread=3.0)
    _track(store, START + 4 * STEP + timedelta(hours=2), 21.0, spread=3.0)  # a gap counts only the cap
    day = store["days"][0]
    assert day["spread_h"] == pytest.approx((2 * 5 + 15) / 60)
    assert day["spread_kh"] == pytest.approx((4.0 * 5 + 2.0 * 5 + 3.0 * 15) / 60)


def test_the_spread_is_counted_also_without_a_target() -> None:
    store = comfort.new_store()
    for index in range(3):
        comfort.track(store, START + index * STEP, 20.0, None, 0.3, window=False, extra=False, heating_off=False, outdoor=0.0, demand=None, tau=None, spread=3.0)
    assert store["days"][0]["spread_h"] == pytest.approx(10 / 60) and sum(store["days"][0][key] for key in comfort.COMFORT_KEYS) == 0


def test_old_days_without_the_new_counters_load_and_damaged_ones_count_nothing() -> None:
    old = {
        "days": [
            {"date": "2026-01-18", "ok": 5.0, "cold": 1.0, "warm": 2.0},
            {"date": "2026-01-19", "ok": 5.0, "cold": 1.0, "warm": 2.0, "warm_idle": "many", "spread_kh": -3.0, "spread_h": float("inf")},
            {"date": "2026-01-20", "ok": 5.0, "cold": 1.0, "warm": 2.0, "warm_idle": 1.5, "spread_kh": 9.0, "spread_h": 3.0},
        ],
        "idle": "yes",
        "spread": -1.0,
    }
    loaded = comfort.load(old)
    assert [day["date"] for day in loaded["days"]] == ["2026-01-18", "2026-01-19", "2026-01-20"]
    assert [(day["warm_idle"], day["spread_kh"], day["spread_h"]) for day in loaded["days"]] == [(0.0, 0.0, 0.0), (0.0, 0.0, 0.0), (1.5, 9.0, 3.0)]
    assert loaded["idle"] is False and loaded["spread"] is None
    # the stored data itself is not changed by loading it
    assert "warm_idle" not in old["days"][0]
    # a store from before the counters, live and replayed, merges with them
    merged = comfort.merge({"days": old["days"][:1]}, {"days": old["days"][2:], "at": START.isoformat(), "idle": True, "spread": 2.5})
    assert [day.get("warm_idle") for day in merged["days"]] == [0.0, 1.5]
    assert merged["idle"] is True and merged["spread"] == 2.5


def test_the_spread_counters_start_again_when_the_rooms_sensors_change() -> None:
    three = ["sensor.c", "sensor.a", "sensor.b"]
    store = comfort.new_store()
    store["days"] = [_day(START.date() - timedelta(days=1), ok=10.0, spread_kh=40.0, spread_h=10.0)]
    _track(store, START, 21.0, spread=4.0, spread_ids=three)
    # the first time the sensors are known: from a store before they were remembered, the counters start again
    assert store["spread_ids"] == ["sensor.a", "sensor.b", "sensor.c"] and store["days"][0]["spread_h"] == 0
    _track(store, START + STEP, 21.0, spread=4.0, spread_ids=list(reversed(three)))  # the same sensors: kept
    day = next(day for day in store["days"] if day["date"] == START.date().isoformat())
    assert day["spread_h"] == pytest.approx(5 / 60)
    # the wrong sensor is removed: the spread counted with it does not count any more, nor its last spread
    store["spread"] = 4.0
    _track(store, START + 2 * STEP, 21.0, spread=1.0, spread_ids=["sensor.a", "sensor.b"])
    assert store["spread_ids"] == ["sensor.a", "sensor.b"]
    assert all(day["spread_h"] == 0 and day["spread_kh"] == 0 for day in store["days"])
    # the comfort hours are kept
    assert store["days"][0]["ok"] == 10.0
    _track(store, START + 3 * STEP, 21.0, spread=1.0, spread_ids=["sensor.a", "sensor.b"])
    assert day["spread_h"] == pytest.approx(5 / 60) and day["spread_kh"] == pytest.approx(5 / 60)
    # without the sensors (None) the counters are left as they are
    _track(store, START + 4 * STEP, 21.0, spread=1.0, spread_ids=None)
    assert store["spread_ids"] == ["sensor.a", "sensor.b"] and day["spread_h"] == pytest.approx(10 / 60)


@pytest.mark.parametrize(("stored", "loaded"), [(["b", "a"], ["a", "b"]), (None, None), ("sensor.a", None), (["a", 3], None), ([], [])])
def test_the_remembered_sensors_load_tolerantly(stored, loaded) -> None:  # type: ignore[no-untyped-def]
    assert comfort.load({"days": [], "spread_ids": stored})["spread_ids"] == loaded


def test_room_signals_sum_the_span() -> None:
    days = [_day(TODAY - timedelta(days=7), warm=5.0, warm_idle=5.0), _day(TODAY - timedelta(days=6), ok=4.0, warm=2.0, warm_idle=1.0, spread_kh=6.0, spread_h=2.0)]
    assert comfort.room_signals(days, TODAY, 7) == {"hours": 6.0, "warm_idle": 1.0, "spread_kh": 6.0, "spread_h": 2.0}


# -- the coordinator, the sensor, the diagnostics -------------------------------------------------------------


async def _setup_two_sensors(hass: HomeAssistant, entry: MockConfigEntry, **options) -> object:  # type: ignore[no-untyped-def]
    rooms = [dict(room) for room in entry.options[CONF_ROOMS]]
    rooms[0][ROOM_TEMPERATURES] = ["sensor.living_temperature", "sensor.living_trv_temperature"]
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_ROOMS: rooms, **options})
    set_plant(hass)
    set_climate(hass, "climate.living_trv", 19.0, 21.0, "heating")
    hass.states.async_set("sensor.living_temperature", "24.5", {"unit_of_measurement": "°C", "device_class": "temperature"})
    hass.states.async_set("sensor.living_trv_temperature", "19.5", {"unit_of_measurement": "°C", "device_class": "temperature"})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry.runtime_data


async def test_the_learn_path_counts_the_spread_of_the_rooms_sensors(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """snapshot() + learn(), as the live updates and the history replay use them."""
    coordinator = await _setup_two_sensors(hass, entry)
    learner = HouseLearner()
    for index in range(4):
        now = START + index * STEP
        coordinator.learn(learner, now, coordinator.snapshot(hass.states.get, now, live=False))
    area = entry.options[CONF_ROOMS][0]["area_id"]
    day = learner.room(area).comfort["days"][0]
    assert day["spread_h"] == pytest.approx(15 / 60) and day["spread_kh"] == pytest.approx(5.0 * 15 / 60)
    # the bathroom has no sensor of its own: no spread
    bath = learner.room(entry.options[CONF_ROOMS][1]["area_id"]).comfort
    assert all(day["spread_h"] == 0 for day in bath["days"])


def _heating_season(coordinator, outdoor: float) -> None:  # type: ignore[no-untyped-def]
    """The learnt days of the last week with a mean outdoor temperature."""
    today = dt_util.now().date()
    coordinator.learner.days = [
        {"date": (today - timedelta(days=days)).isoformat(), "samples": 288, "indoor": 22.0, "outdoor": outdoor} for days in (3, 2, 1)
    ]


async def test_the_learn_path_counts_warm_with_the_valve_closed_only_while_another_room_is_heated(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    rooms = entry.options[CONF_ROOMS]
    assert rooms[0][ROOM_VALVES] == ["sensor.living_heating_power"]
    set_plant(hass)
    # the living room 24 °C against 21 °C with its valve closed
    set_climate(hass, "climate.living_trv", 24.0, 21.0, "idle")
    hass.states.async_set("sensor.living_temperature", "24.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    hass.states.async_set("sensor.living_heating_power", "0", {"unit_of_measurement": "%"})
    set_climate(hass, "climate.bath_trv", 19.0, 22.0, "heating")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    learner = HouseLearner()
    area = rooms[0]["area_id"]
    for index in range(3):
        now = START + index * STEP
        coordinator.learn(learner, now, coordinator.snapshot(hass.states.get, now, live=False))
    day = learner.room(area).comfort["days"][0]
    assert day["warm"] == pytest.approx(10 / 60) and day["warm_idle"] == pytest.approx(10 / 60)
    # the bathroom stops heating too: nothing heated elsewhere, the living room is only warm
    set_climate(hass, "climate.bath_trv", 21.0, 18.0, "idle")
    for index in range(3, 6):
        now = START + index * STEP
        coordinator.learn(learner, now, coordinator.snapshot(hass.states.get, now, live=False))
    # the interval from the last sample with the bathroom heating still counts; the two after it do not
    assert day["warm"] == pytest.approx(25 / 60) and day["warm_idle"] == pytest.approx(15 / 60)


async def test_no_day_degree_unless_every_room_with_thermostats_is_controlled(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    rooms = [dict(room) for room in entry.options[CONF_ROOMS]]
    rooms[1][ROOM_CONTROL] = False  # the bathroom keeps its own thermostat
    options = {CONF_MANUAL_UA: 130.6, CONF_DAY_TEMPERATURE: 23.0, CONF_HEAT_PRICE: 0.75, CONF_SUMMER_TEMPERATURE: 17.0, CONF_ROOMS: rooms}
    hass.config_entries.async_update_entry(entry, options={**entry.options, **options})
    set_plant(hass)
    set_climate(hass, "climate.living_trv", 21.0, 21.0)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    _heating_season(coordinator, 4.0)
    coordinator.control.enabled = True
    assert coordinator.calculate(dt_util.now(), learn=False).improvements == []
    # every room controlled, but the switch off: the plan is not applied either
    rooms[1][ROOM_CONTROL] = True
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_ROOMS: rooms})
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    _heating_season(coordinator, 4.0)
    coordinator.control.enabled = False
    assert coordinator.calculate(dt_util.now(), learn=False).improvements == []
    coordinator.control.enabled = True
    assert [item["kind"] for item in coordinator.calculate(dt_util.now(), learn=False).improvements] == ["day_degree"]


async def test_the_suggestions_sensor(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    options = {CONF_MANUAL_UA: 130.6, CONF_DAY_TEMPERATURE: 23.0, CONF_NIGHT_START: "21:00:00", CONF_NIGHT_END: "07:00:00", CONF_HEAT_PRICE: 0.75}
    coordinator = await _setup_two_sensors(hass, entry, **options)
    entity_id = er.async_get(hass).async_get_entity_id("sensor", "degree_dealer", f"{entry.entry_id}_suggestions")
    assert entity_id is not None
    # the thermostats are not controlled: the plan's temperature is not the rooms', nothing yet in the rooms
    assert hass.states.get(entity_id).state == "0" and hass.states.get(entity_id).attributes["suggestions"] == []

    area = entry.options[CONF_ROOMS][0]["area_id"]
    today = dt_util.now().date().isoformat()
    coordinator.learner.room(area).comfort["days"] = [
        {"date": today, "ok": 9.0, "cold": 0.0, "warm": 16.0, "warm_idle": 16.0, "spread_kh": 92.0, "spread_h": 20.0}
    ]
    coordinator.control.enabled = True
    # the heating season: no learnt days with an outdoor temperature yet, so no day degree
    assert [item["kind"] for item in coordinator.calculate(dt_util.now(), learn=False).improvements] == ["warm_idle", "sensor_spread"]
    _heating_season(coordinator, 4.0)
    coordinator.async_set_updated_data(coordinator.calculate(dt_util.now(), learn=False))
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert state.state == "3"
    day, warm, spread = state.attributes["suggestions"]
    assert (day["kind"], day["kwh_month"], day["cost_month"], day["days"]) == ("day_degree", 55, 41, 7)
    assert (warm["kind"], warm["area_id"], warm["share"]) == ("warm_idle", area, 64)
    assert spread["entity_ids"] == ["sensor.living_temperature", "sensor.living_trv_temperature"] and spread["spread"] == 4.6
    # the last week was warmer than the summer stop's outdoor temperature (17 °C), with the summer stop off: none
    _heating_season(coordinator, 18.0)
    assert [item["kind"] for item in coordinator.calculate(dt_util.now(), learn=False).improvements] == ["warm_idle", "sensor_spread"]

    # the summer stop on and active: no day degree
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_SUMMER_STOP: True})
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    coordinator.learner.room(area).comfort["days"] = [{"date": today, "ok": 30.0, "cold": 0.0, "warm": 0.0}]
    _heating_season(coordinator, 4.0)
    coordinator.control.enabled = True
    coordinator.control.summer.active = True
    data = coordinator.calculate(dt_util.now(), learn=False)
    assert data.improvements == []

    # the diagnostics replace the room's name and area id in the suggestions too
    data.improvements = [{**warm, "room": "Living room"}]
    coordinator.async_set_updated_data(data)
    diagnostics = json.dumps(await async_get_config_entry_diagnostics(hass, entry), ensure_ascii=False)
    shown = json.loads(diagnostics)["data"]["improvements"][0]
    assert shown["area_id"].startswith("room_") and shown["room"].startswith("room_")
    assert area not in diagnostics and "Living room" not in diagnostics


# -- the dashboard -----------------------------------------------------------------------------------------------------


def _config(language: str = "en") -> dict:
    sensors = {key: f"sensor.dd_{key}" for key in dd.SENSOR_KEYS}
    return dd.build_dashboard(dd.load_texts(language), sensors, {"supply": "sensor.supply"}, [], "DKK", "supply")


def test_the_overview_shows_the_suggestions_only_while_there_are_some() -> None:
    texts = dd.load_texts("en")
    views = {view["path"]: view for view in _config()["views"]}
    overview, analysis = views["overview"], views["analysis"]
    cards = [card for section in overview["sections"] for card in section["cards"]]
    index = next(i for i, card in enumerate(cards) if card.get("heading") == texts["section_suggestions"])
    shown = cards[index : index + 3]
    # its heading, the plain Read more and the list, each hidden while the sensor counts none
    assert all(card["visibility"] == [{"condition": "numeric_state", "entity": "sensor.dd_suggestions", "above": 0}] for card in shown)
    assert texts["easy_suggestions"] in shown[1]["content"] and "state_attr(e, 'suggestions')" in shown[2]["content"]
    assert sum("visibility" in card for card in cards) == 3
    # the Read more covers the three kinds the list can show
    for word in ("**Day temperature**", "**Too warm with the radiator closed**", "**Sensors that disagree**"):
        assert word in texts["easy_suggestions"]
    # the analysis has the full explanation with the thresholds, the sensor and the list (always shown)
    analysis_cards = [card for section in analysis["sections"] for card in section["cards"]]
    at = next(i for i, card in enumerate(analysis_cards) if card.get("heading") == texts["section_suggestions"])
    section = analysis_cards[at : at + 4]
    assert texts["help_suggestions"] in section[1]["content"] and section[2]["entities"][0]["entity"] == "sensor.dd_suggestions"
    assert "visibility" not in section[3]
    for value in ("22 °C", "30 %", "12", "2.5 K", "7 days", "summer stop", "sun and people", "1.8", "1 kWh", "every room", "1 %"):
        assert value in texts["help_suggestions"], value


def test_no_suggestions_section_without_the_sensor() -> None:
    texts = dd.load_texts("en")
    sensors = {key: f"sensor.dd_{key}" for key in dd.SENSOR_KEYS if key != "suggestions"}
    config = dd.build_dashboard(texts, sensors, {}, [], "DKK", "none")
    assert texts["section_suggestions"] not in json.dumps(config, ensure_ascii=False)


@pytest.mark.parametrize("language", dd.LANGUAGES)
def test_every_language_has_the_placeholders_of_its_suggestions(language: str) -> None:
    english, texts = dd.load_texts("en"), dd.load_texts(language)
    for kind in dd.SUGGESTION_KINDS:
        key = f"suggestion_{kind}"
        assert sorted(re.findall(r"\{\w+\}", texts[key])) == sorted(re.findall(r"\{\w+\}", english[key])), (language, key)
    # every placeholder becomes a value of the template
    assert not any(re.search(r"\{\w+\}", text) for text in dd._suggestion_texts(texts, "DKK").values())


async def test_the_suggestions_render(hass: HomeAssistant) -> None:
    texts = dd.load_texts("en")
    content = dd._fill(dd.SUGGESTIONS, {**texts, **dd._suggestion_texts(texts, "DKK")}, suggestions="sensor.suggestions", indoor="sensor.indoor")
    hass.states.async_set("sensor.indoor", "21.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.air", "24.6", {"unit_of_measurement": "°C", "friendly_name": "Air sensor"})
    items = [
        {"kind": "day_degree", "temperature": 23.0, "days": 7, "kwh_month": 55, "cost_month": 41},
        {"kind": "warm_idle", "room": "Utility", "share": 64},
        {"kind": "sensor_spread", "room": "Utility", "spread": 4.6, "entity_ids": ["sensor.air", "sensor.gone"]},
    ]
    hass.states.async_set("sensor.suggestions", "3", {"suggestions": items})
    rendered = Template(content, hass).async_render(parse_result=False)
    assert "day temperature of up to 23.0 °C on 7 of the week's 7 days" in rendered
    assert "saves up to ≈ 55 kWh (≈ 41 DKK) a month in the heating season" in rendered
    assert "In **Utility** it was too warm 64 % of the time" in rendered
    # the spread as a difference (K), with each sensor and what it shows now
    assert "differ by 4.6 K on average" in rendered and "  - Air sensor: 24.6 °C" in rendered and "sensor.gone: unknown" in rendered
    # without a price only the heat
    hass.states.async_set("sensor.suggestions", "1", {"suggestions": [{**items[0], "cost_month": None}]})
    rendered = Template(content, hass).async_render(parse_result=False)
    assert "up to ≈ 55 kWh a month" in rendered and "DKK" not in rendered
    # in °F: the temperature in °F, the spread as °F and the saving per 1 °F (the saving per K / 1.8)
    hass.states.async_set("sensor.indoor", "70.0", {"unit_of_measurement": "°F"})
    hass.states.async_set("sensor.suggestions", "2", {"suggestions": [items[0], items[2]]})
    rendered = Template(content, hass).async_render(parse_result=False)
    assert "day temperature of up to 73.4 °F" in rendered and "up to ≈ 31 kWh (≈ 23 DKK) a month" in rendered
    assert "55 kWh" not in rendered and "differ by 8.3 °F" in rendered
    # none (the analysis page), and the sensor not there yet
    hass.states.async_set("sensor.suggestions", "0", {"suggestions": []})
    assert texts["suggestions_none"] in Template(content, hass).async_render(parse_result=False)
    hass.states.async_remove("sensor.suggestions")
    assert texts["suggestions_none"] in Template(content, hass).async_render(parse_result=False)
    # every language renders the numbers in its own text
    hass.states.async_set("sensor.indoor", "21.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.suggestions", "3", {"suggestions": items})
    for language in dd.LANGUAGES:
        other = dd.load_texts(language)
        text = dd._fill(dd.SUGGESTIONS, {**other, **dd._suggestion_texts(other, "DKK")}, suggestions="sensor.suggestions", indoor="sensor.indoor")
        rendered = Template(text, hass).async_render(parse_result=False)
        for value in ("23.0 °C", " 7 ", "≈ 55 kWh (≈ 41 DKK)", "**Utility**", "64 %", "4.6 K", "Air sensor: 24.6 °C"):
            assert value in rendered, (language, value)
        assert not re.search(r"\{\w+\}", rendered), language
