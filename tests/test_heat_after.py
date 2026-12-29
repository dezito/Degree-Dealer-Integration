"""A night that heats up after its end (no preheat): the economics, the record and its verdict, the control and the
plan shown, all until the house is warm again (warm_at), not until the night's end."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import async_mock_service

from custom_components.degree_dealer.const import CONF_NIGHT_END, CONF_NIGHT_START, default_options
from custom_components.degree_dealer.controller import heating_after
from custom_components.degree_dealer.learning import HouseLearner
from custom_components.degree_dealer.model import (
    HEAT_AFTER_MAX_HOURS,
    SetbackInputs,
    heat_after_ok,
    heat_up_hours,
    plan_setback,
    setback_hours,
    simulate_setback,
)
from custom_components.degree_dealer.nights import (
    NIGHT_TAIL,
    finish_night,
    house_sample,
    moved_night,
    new_night,
    observe_night,
    recoverable_depth,
    start_rooms,
    _usable_rate,
    cut_heat_up,
    recovery_start,
    warm_at,
)
from custom_components.degree_dealer.outlook import PlannedNight, outlook
from custom_components.degree_dealer.plant_control import night_plan_now
from custom_components.degree_dealer.weekly import house_plan

from .test_night_plan import _at, _refresh, _setup, _switch

TZ = ZoneInfo("Europe/Copenhagen")
START = datetime(2026, 1, 10, 21, 0, tzinfo=TZ)
END = datetime(2026, 1, 11, 7, 0, tzinfo=TZ)
STEP = timedelta(minutes=5)

INPUTS = SetbackInputs(
    comfort=22.0, outdoor=0.0, hours=10.0, ua=200.0, time_constant=30.0, heat_up_rate=0.5, heat_price=1.0,
    return_penalty=0.0, recovery_return_rise=0.0, min_room_temperature=16.0,
)


def test_the_setback_lasts_until_the_house_is_warm_again() -> None:
    after = replace(INPUTS, heat_after=True)
    # 2 K at 0.5 K/h and half an hour: heating starts when the night ends and lasts 4.5 h after it
    assert heat_up_hours(2.0, 0.5) == 4.5
    assert setback_hours(after, 2.0) == (10.0, 14.5)
    assert setback_hours(INPUTS, 2.0) == (5.5, 10.0)
    curve: list[tuple[float, float]] = []
    late, early = simulate_setback(after, 2.0, curve), simulate_setback(INPUTS, 2.0)
    # cooler for longer (both reach the night's 20 °C): it saves more, and the heat-up is paid for after the night
    assert late.saving_kwh > early.saving_kwh
    assert late.kelvin_hours > early.kelvin_hours
    assert late.lowest_temperature == early.lowest_temperature == 20.0
    assert late.recovery_hours == early.recovery_hours > 0
    # the curve goes on until warm again
    assert curve[-1][0] == pytest.approx(14.5)
    assert curve[-1][1] == pytest.approx(22.0)


def test_a_setback_that_would_be_cool_too_long_after_the_night_is_no_option() -> None:
    after = replace(INPUTS, heat_after=True, heat_up_rate=0.25)
    # 0.25 K/h: 1.5 K is warm again within 6.5 h, 2 K would take 8.5 h
    assert heat_after_ok(1.5, 0.25) and not heat_after_ok(2.0, 0.25)
    assert HEAT_AFTER_MAX_HOURS == 8.0
    depths = [option.depth for option in plan_setback(after, 3.0, 0.0)[1]]
    assert depths and max(depths) == 1.5
    assert recovery_start(START, END, 2.0, 0.25, None, True) is None
    assert recovery_start(START, END, 1.5, 0.25, None, True) == END
    # the deepest test: the house is warm again within the hours allowed after the night
    assert recoverable_depth(START, END, 0.25, None, True) == 1.5
    assert recoverable_depth(START, START + timedelta(hours=1), 1.0, None, True) == 0.0


def test_warm_at() -> None:
    assert warm_at(END, 2.0, 1.0, None, True) == END + timedelta(hours=2.5)
    assert warm_at(END, 2.0, 1.0, None, False) == END
    assert warm_at(END, 0.0, 1.0, None, True) == END
    # in real time, also with the dead time and its slack
    assert warm_at(END, 1.0, 1.0, 0.4, True) == END + timedelta(hours=1.4 + 1 / 3)


def _night(warm_hours: float, *, window_at: float | None = None) -> dict:
    """A 2 K night heated up after its end (warm_at 2.5 h after it): the house cools to 20 °C, heating starts at the
    night's end, and the house is warm again warm_hours after it."""
    plan_warm = END + timedelta(hours=2.5)
    night = new_night(START, END, 22.0, 22.0, "advice", END.isoformat(), True, warm_at=plan_warm.isoformat(), heat_after=True)
    now = START
    while now < plan_warm + NIGHT_TAIL:
        hours = (now - START).total_seconds() / 3600
        after = hours - 10.0
        indoor = 22.0 - 2.0 * min(hours / 5, 1.0) if after < 0 else min(20.0 + 2.0 * after / warm_hours, 22.0)
        setpoint = 22.0 if after >= 0 else 20.0
        observe_night(night, now, indoor, setpoint, 30.0, 0.0, window_at is not None and abs(after - window_at) < 0.01, 0.3)
        now += STEP
    return night


def test_the_comfort_is_judged_when_the_plan_has_the_house_warm_again() -> None:
    on_time = finish_night(_night(2.0))
    assert on_time["comfort_reached"] is True
    assert on_time["warm_at"] == (END + timedelta(hours=2.5)).isoformat()
    # the heat-up after the night is measured from the night's end, as a recovery within it
    assert on_time["heat_up_rate"] == pytest.approx(1.0, abs=0.05)
    assert finish_night(_night(4.0))["comfort_reached"] is False
    # the setback's degree hours go on until warm again, as the model works them out
    assert on_time["measured"]["kelvin_hours"] > 15.0


def test_a_window_while_it_heats_up_after_the_night_leaves_the_morning_unjudged() -> None:
    aired = finish_night(_night(2.0, window_at=1.0))
    # the night itself was set back undisturbed: still a valid record, its comfort is not judged
    assert aired["reason"] is None
    assert (aired["unjudged"], aired["comfort_reached"]) == (True, None)
    # also airing on waking, 5 minutes after the night's end: the night had cooled by then
    assert finish_night(_night(2.0, window_at=1 / 12))["unjudged"] is True
    assert finish_night(_night(2.0, window_at=1 / 12))["reason"] is None
    # a window in the night is a window in the night, as before
    assert finish_night(_night(2.0, window_at=-2.0))["reason"] == "window"
    # an aired morning teaches no heat-up rate
    assert not _usable_rate({**aired, "heat_up_rate": 1.0})
    assert _usable_rate({**aired, "heat_up_rate": 1.0, "unjudged": False})


def test_the_outdoor_temperature_is_the_night_s_own() -> None:
    night = new_night(START, END, 22.0, 22.0, "advice", END.isoformat(), True, warm_at=(END + timedelta(hours=2)).isoformat())
    now = START
    while now < END + timedelta(hours=2):
        observe_night(night, now, 21.0, 21.0, 30.0, 0.0 if now < END else 10.0, False, 0.3)
        now += STEP
    assert finish_night(night)["outdoor"] == 0.0


def test_a_moved_night_still_heats_up_after_its_end() -> None:
    plan = {"start": START.isoformat(), "end": END.isoformat(), "depth": 1.0, "recovery_start": END.isoformat(), "heat_after": True, "heat_up_rate": 1.0}
    moved = moved_night(plan, START, END + timedelta(hours=1), START + timedelta(hours=2))
    assert moved is not None
    assert moved["recovery_start"] == (END + timedelta(hours=1)).isoformat()
    assert moved["warm_at"] == (END + timedelta(hours=2.5)).isoformat()


def test_the_learner_watches_the_heat_up_after_the_night() -> None:
    learner = HouseLearner()
    assert not learner.heating_after(END) and learner.night_tail(NIGHT_TAIL) == NIGHT_TAIL
    learner.night = new_night(START, END, 22.0, 22.0, "advice", END.isoformat(), True, warm_at=(END + timedelta(hours=2)).isoformat())
    assert learner.night_tail(NIGHT_TAIL) == NIGHT_TAIL + timedelta(hours=2)
    assert not learner.heating_after(END - STEP)
    assert learner.heating_after(END) and learner.heating_after(END + timedelta(hours=1, minutes=55))
    assert not learner.heating_after(END + timedelta(hours=2))


def _plan_dict(**values):  # type: ignore[no-untyped-def]
    return {
        "start": START.isoformat(), "end": END.isoformat(), "depth": 2.0, "recovery_start": END.isoformat(),
        "warm_at": (END + timedelta(hours=2.5)).isoformat(), "heat_after": True, **values,
    }


def test_the_control_keeps_the_night_while_it_heats_up_after_it() -> None:
    nights = {CONF_NIGHT_START: "21:00:00", CONF_NIGHT_END: "07:00:00"}
    house = house_plan({**default_options(), **nights})
    night = heating_after(_plan_dict(), END + timedelta(minutes=5), house, {})
    assert night is not None
    assert (night.start, night.end, night.depth, night.recovery_start) == (START, END, 2.0, END)
    # not before the night's end, nor once warm again, nor without a setback
    assert heating_after(_plan_dict(), END - STEP, house, {}) is None
    assert heating_after(_plan_dict(), END + timedelta(hours=2.5), house, {}) is None
    assert heating_after(_plan_dict(depth=0.0), END + STEP, house, {}) is None
    assert heating_after(None, END + STEP, house, {}) is None
    # the weekly plan gives something else (an away period from 08:00): the heat-up ends with it
    away = house_plan({**default_options(), **nights, "away_periods": {"sunday": [["08:00", "15:00"]]}})
    assert heating_after(_plan_dict(), END + timedelta(minutes=30), away, {}) is not None
    assert heating_after(_plan_dict(), END + timedelta(hours=1), away, {}) is None


def test_the_plant_sees_the_heat_up_after_the_night_as_a_recovery() -> None:
    tonight = {"start": (START + timedelta(days=1)).isoformat(), "recovery_start": None}
    data = SimpleNamespace(heat_after=_plan_dict(), night_plan=tonight, window=(START + timedelta(days=1), END + timedelta(days=1)))
    # the ended night's plan, which ends when warm again, not tonight's
    assert night_plan_now(data, True) == (_plan_dict(), (END + timedelta(hours=2.5)).isoformat())
    # outside a night: tonight's plan, and no end
    assert night_plan_now(data, False) == (tonight, None)
    running = SimpleNamespace(heat_after=None, night_plan=tonight, window=(START, END))
    assert night_plan_now(running, True) == (tonight, END.isoformat())


def _rows(rows):  # type: ignore[no-untyped-def]
    return [(row["start"].astimezone(TZ).strftime("%a %H:%M"), row["temperature"], row["reason"], row["fixed"]) for row in rows]


def test_the_next_day_shows_the_heat_up_after_the_night() -> None:
    # day 21 °C, nights from 22:00 to 06:00; 2 K tonight, warm again at 08:30
    house = house_plan(default_options())
    now = datetime(2027, 1, 4, 12, 0, tzinfo=TZ)
    night = PlannedNight(
        datetime(2027, 1, 4, 22, 0, tzinfo=TZ), datetime(2027, 1, 5, 6, 0, tzinfo=TZ), 2.0, datetime(2027, 1, 5, 6, 0, tzinfo=TZ), False,
        datetime(2027, 1, 5, 8, 30, tzinfo=TZ),
    )
    assert _rows(outlook(now, house, {}, night, 16.0, hours=24)) == [
        ("Mon 12:00", 21.0, "day", True),
        ("Mon 22:00", 19.0, "night", False),
        ("Tue 06:00", 21.0, "recovery", False),
        ("Tue 08:30", 21.0, "day", True),
    ]
    # the morning after: the night that has ended heats up until 08:30
    ended = replace(night, fixed=True)
    rows = _rows(outlook(datetime(2027, 1, 5, 7, 0, tzinfo=TZ), house, {}, None, 16.0, after=ended, hours=24))
    assert rows[:2] == [("Tue 07:00", 21.0, "recovery", True), ("Tue 08:30", 21.0, "day", True)]


async def _control(hass: HomeAssistant, entry) -> None:  # type: ignore[no-untyped-def]
    """Degree Dealer controls the thermostats: only then it heats up after the night without preheat."""
    async_mock_service(hass, "climate", "set_temperature")
    await entry.runtime_data.control.async_set_enabled(True)


async def test_the_night_heats_up_after_its_end_in_the_control(hass: HomeAssistant, entry, freezer) -> None:
    await _setup(hass, entry, freezer, _at(10, 18))
    coordinator = entry.runtime_data
    await _control(hass, entry)
    await _switch(hass, True)  # a test night of 1 K, warm again at 08:30 (nothing learnt: 1 K/h and 30 minutes)
    await _refresh(hass, entry, freezer, _at(10, 20, 5))
    plan = coordinator.learner.night_plan
    assert (plan["heat_after"], plan["recovery_start"], plan["warm_at"]) == (True, _at(11, 7).isoformat(), _at(11, 8, 30).isoformat())
    await _refresh(hass, entry, freezer, _at(10, 23))
    assert {room.reason for room in coordinator.control.plans.values()} == {"night"}
    # the night has ended, its heat-up has not: still the night's, in steps
    await _refresh(hass, entry, freezer, _at(11, 7, 5))
    assert coordinator.data.heat_after == plan
    assert coordinator.data.night_plan is None
    assert {room.reason for room in coordinator.control.plans.values()} == {"recovery"}
    assert all(room.recovering for room in coordinator.control.plans.values())
    # warm again by the plan: the day
    await _refresh(hass, entry, freezer, _at(11, 8, 35))
    assert coordinator.data.heat_after is None
    assert {room.reason for room in coordinator.control.plans.values()} == {"day"}


async def test_preheat_switched_before_the_night_plans_it_anew(hass: HomeAssistant, entry, freezer) -> None:
    await _setup(hass, entry, freezer, _at(10, 18))
    await _control(hass, entry)
    await _switch(hass, True)
    await _refresh(hass, entry, freezer, _at(10, 20, 5))
    assert entry.runtime_data.learner.night_plan["heat_after"] is True
    hass.config_entries.async_update_entry(entry, options={**entry.options, "preheat": True})
    await hass.async_block_till_done()
    await _refresh(hass, entry, freezer, _at(10, 20, 10))
    plan = entry.runtime_data.learner.night_plan
    # warm again when the night ends: 1 K at 1 K/h and 30 minutes before it
    assert (plan["heat_after"], plan["recovery_start"], plan["warm_at"]) == (False, _at(11, 5, 30).isoformat(), _at(11, 7).isoformat())
    # in the night it is kept
    await _refresh(hass, entry, freezer, _at(10, 22))
    hass.config_entries.async_update_entry(entry, options={**entry.options, "preheat": False})
    await hass.async_block_till_done()
    await _refresh(hass, entry, freezer, _at(10, 22, 5))
    assert entry.runtime_data.learner.night_plan["heat_after"] is False


async def test_without_the_control_the_night_ends_warm_as_before(hass: HomeAssistant, entry, freezer) -> None:
    # the owner's own automation runs the thermostats: preheat off changes nothing for it
    await _setup(hass, entry, freezer, _at(10, 18))
    await _switch(hass, True)
    await _refresh(hass, entry, freezer, _at(10, 20, 5))
    plan = entry.runtime_data.learner.night_plan
    assert (plan["heat_after"], plan["recovery_start"], plan["warm_at"]) == (False, _at(11, 5, 30).isoformat(), _at(11, 7).isoformat())


def test_the_saving_after_the_night_counts_only_until_sunrise() -> None:
    whole = simulate_setback(replace(INPUTS, heat_after=True), 2.0)
    dark = simulate_setback(replace(INPUTS, heat_after=True, saving_after=1.0), 2.0)
    none = simulate_setback(replace(INPUTS, heat_after=True, saving_after=0.0), 2.0)
    # the sun warms the house after it: less is counted, the degree hours stay the same
    assert none.saving_kwh < dark.saving_kwh < whole.saving_kwh
    assert none.kelvin_hours == dark.kelvin_hours == whole.kelvin_hours
    # without heat_after saving_after does nothing
    assert simulate_setback(replace(INPUTS, saving_after=0.0), 2.0).saving_kwh == simulate_setback(INPUTS, 2.0).saving_kwh


def test_the_weekly_plan_s_next_change_ends_the_setback() -> None:
    # 4.5 h to warm again, the plan gives something else after 2 h
    assert setback_hours(replace(INPUTS, heat_after=True, heat_after_until=2.0), 2.0) == (10.0, 12.0)
    assert setback_hours(replace(INPUTS, heat_after=True, heat_after_until=-1.0), 2.0) == (10.0, 10.0)


def test_warm_at_steps_in_real_time_across_the_clock_change() -> None:
    # the clocks go forward at 02:00 on 28 March 2027: 2.5 h after 01:30 is 05:00 on the wall
    end = datetime(2027, 3, 28, 1, 30, tzinfo=TZ)
    assert warm_at(end, 2.0, 1.0, None, True) == datetime(2027, 3, 28, 5, 0, tzinfo=TZ)


def test_the_heat_up_after_the_night_is_kept_across_a_restart() -> None:
    learner = HouseLearner()
    plan = _plan_dict(mode="advice", decided_at=(START - timedelta(minutes=55)).isoformat())
    learner.heat_after_plan = plan
    assert HouseLearner.from_dict(learner.to_dict()).heat_after_plan == plan
    assert HouseLearner.from_dict(HouseLearner().to_dict()).heat_after_plan is None


def test_a_heat_up_cut_by_the_weekly_plan_is_not_measured_beyond_it() -> None:
    # the plan changes 1 h after the night: the house is not warm by then, nor is that a cold morning
    cut = END + timedelta(hours=1)
    night = new_night(START, END, 22.0, 22.0, "advice", END.isoformat(), True, warm_at=cut.isoformat(), heat_after=True, heat_cut=True)
    now = START
    while now < cut + NIGHT_TAIL:
        after = (now - END).total_seconds() / 3600
        indoor = 20.0 if after < 0 else min(20.0 + after, 22.0)  # warm again 2 h after the night, past the cut
        observe_night(night, now, indoor, 22.0 if after >= 0 else 20.0, 30.0, 0.0, False, 0.3)
        now += STEP
    record = finish_night(night)
    assert night["comfort_at"] is None
    assert (record["heat_cut"], record["heat_after"]) == (True, True)
    # a moved night keeps the cut
    moved = moved_night(_plan_dict(warm_at=cut.isoformat(), heat_cut=True, heat_up_rate=1.0), START, END, START + timedelta(hours=2))
    assert moved is not None and moved["warm_at"] == cut.isoformat()


def test_a_weekly_plan_changed_after_the_cut_was_worked_out_still_ends_the_heat_up() -> None:
    plan = _plan_dict(rate_learnt=True)
    # a change after warm again, or before the night's end, is none of the heat-up's
    assert not cut_heat_up(plan, END + timedelta(hours=3))
    assert not cut_heat_up(plan, END - STEP)
    assert not cut_heat_up(plan, None)
    assert not cut_heat_up(_plan_dict(heat_after=False), END + timedelta(hours=1))
    assert plan == _plan_dict(rate_learnt=True)
    # an away period from 08:00, edited in the morning: ends there, and the morning is not judged
    assert cut_heat_up(plan, END + timedelta(hours=1))
    assert (plan["warm_at"], plan["heat_cut"], plan["rate_learnt"]) == ((END + timedelta(hours=1)).isoformat(), True, False)
    # a cut night that was not warm by then teaches no rate either
    assert not _usable_rate({"heat_up_rate": 0.5, "heat_cut": True, "heat_up_rate_bound": True})
    assert _usable_rate({"heat_up_rate": 0.5, "heat_cut": True, "heat_up_rate_bound": False})


async def test_an_away_period_set_in_the_morning_ends_the_heat_up(hass: HomeAssistant, entry, freezer) -> None:
    await _setup(hass, entry, freezer, _at(10, 18))
    coordinator = entry.runtime_data
    await _control(hass, entry)
    await _switch(hass, True)  # warm again at 08:30
    await _refresh(hass, entry, freezer, _at(10, 20, 5))
    await _refresh(hass, entry, freezer, _at(10, 21, 5))
    await _refresh(hass, entry, freezer, _at(11, 7, 5))
    assert coordinator.data.heat_after["warm_at"] == _at(11, 8, 30).isoformat()
    # away from 08:00 on Sunday, set while it heats up: the heat-up ends then, and that morning is not judged
    hass.config_entries.async_update_entry(entry, options={**entry.options, "away_periods": {"sunday": [["08:00", "15:00"]]}})
    await hass.async_block_till_done()
    await _refresh(hass, entry, freezer, _at(11, 7, 10))
    ended = coordinator.data.heat_after
    assert (ended["warm_at"], ended["heat_cut"], ended["rate_learnt"]) == (_at(11, 8).isoformat(), True, False)
    record = coordinator.learner.night
    assert record is not None and (record["warm_at"], record["heat_cut"], record["rate_learnt"]) == (_at(11, 8).isoformat(), True, False)


def test_a_room_aired_on_waking_is_not_left_out_and_the_morning_is_not_judged() -> None:
    night = new_night(START, END, 22.0, 22.0, "advice", END.isoformat(), True, warm_at=(END + timedelta(hours=2)).isoformat(), heat_after=True)
    closed = {"a": (20.0, 22.0, False, False), "b": (20.0, 22.0, False, False)}
    start_rooms(night, {"a": (22.0, 22.0, False, False), "b": (22.0, 22.0, False, False)})
    house_sample(night, END - STEP, closed)
    aired = {**closed, "a": (19.0, 22.0, True, False)}
    sample = house_sample(night, END + STEP, aired)
    # no room left out (the night is still valid), the morning is not judged
    assert (night.get("opened"), night.get("unjudged")) == ([], True)
    assert sample[3] is True
    # in the night the same window leaves its room out, as before
    before = new_night(START, END, 22.0, 22.0, "advice", END.isoformat(), True, warm_at=(END + timedelta(hours=2)).isoformat(), heat_after=True)
    start_rooms(before, {"a": (22.0, 22.0, False, False), "b": (22.0, 22.0, False, False)})
    house_sample(before, END - STEP, aired)
    assert (before["opened"], before.get("unjudged")) == (["a"], None)


def test_a_late_cut_keeps_a_verdict_already_reached() -> None:
    warm = _plan_dict(rate_learnt=True, comfort_at=(END + timedelta(minutes=50)).isoformat())
    assert not cut_heat_up(warm, END + timedelta(hours=1, minutes=20))
    assert (warm["rate_learnt"], warm.get("heat_cut")) == (True, None)
