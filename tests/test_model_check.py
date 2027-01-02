"""The model check in shadow mode: what the plan predicted against what the night and the meter measured."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers.template import Template

from custom_components.degree_dealer import dashboard as dd
from custom_components.degree_dealer.dashboard import MODEL, SETBACK, load_texts
from custom_components.degree_dealer.learning import HouseLearner
from custom_components.degree_dealer.model import SetbackOption, energy_check
from custom_components.degree_dealer.nights import (
    CHECK_NIGHTS,
    finish_night,
    model_check,
    new_night,
    night_prediction,
    observe_night,
    two_stage_in_use,
)

from .test_night_plan import SETBACK as SETBACK_SENSOR, _at, _refresh, _setup

TZ = ZoneInfo("Europe/Copenhagen")
START = datetime(2026, 1, 10, 21, 0, tzinfo=TZ)
END = datetime(2026, 1, 11, 7, 0, tzinfo=TZ)
STEP = timedelta(minutes=5)
PREDICTED = {
    "depth": 2.0, "drop": 1.5, "saving_kwh": 2.5, "recovery_hours": 1.5, "ua": 200.0, "heat_up_rate": 1.0, "rate_learnt": True
}


def _record(warm_hour: float | None, *, offset: float = 0.0) -> dict:
    """A 2 K night at 22 °C comfort: the house falls 2 K over 5 hours, heating starts at 7.5 h (as
    planned), warm again at warm_hour. offset: the room sensors read this much above the setpoints."""
    planned = (START + timedelta(hours=7.5)).isoformat()
    night = new_night(START, END, 22.0, 22.0 + offset, "advice", planned, True, dict(PREDICTED), -3.0, "forecast")
    now = START
    while now < END + timedelta(hours=1):
        hours = (now - START).total_seconds() / 3600
        recovered = hours >= 7.5
        warm = warm_hour is not None and hours >= warm_hour
        indoor = 22.0 + offset - (0.0 if warm else 2.0 * min(hours / 5, 1.0))
        observe_night(night, now, indoor, 22.0 if recovered else 20.0, 30.0, -2.0, False, 0.3)
        now += STEP
    return finish_night(night)


def test_a_night_records_what_it_did_in_the_terms_of_the_model() -> None:
    record = _record(9.5)
    assert record["valid"] and record["depth"] == 2.0
    assert record["predicted"] == PREDICTED
    assert (record["outdoor_planned"], record["outdoor_planned_source"], record["outdoor"]) == (-3.0, "forecast", -2.0)
    measured = record["measured"]
    assert measured["drop"] == 2.0
    # 2 K reached over 5 h (5 K*h), then 2 K for 4.5 h (9 K*h), measured every 5 minutes
    assert measured["kelvin_hours"] == pytest.approx(14.0, abs=0.1)
    # heating from 7.5 h, warm again at 9.5 h, 2 K up
    assert (measured["recovery_hours"], measured["recovery_rise"], measured["recovery_bound"]) == (2.0, 2.0, False)


def test_a_heat_up_that_never_finished_counts_with_the_time_so_far() -> None:
    measured = _record(None)["measured"]
    # still heating when the watch ended an hour after the night (the last sample at 10:55 h)
    assert measured["recovery_bound"] is True
    assert measured["recovery_hours"] == pytest.approx(3.5 - 5 / 60, abs=0.01)
    # it did not rise at all
    assert measured["recovery_rise"] == 0.0


@pytest.mark.parametrize("offset", [0.6, -0.6])
def test_sensors_that_read_off_the_setpoints_measure_the_same_night(offset: float) -> None:
    # the setpoints went down 2 K; the sensors read 0.6 K above (or below) them all night
    measured = _record(9.5, offset=offset)["measured"]
    assert measured["drop"] == 2.0
    assert measured["kelvin_hours"] == pytest.approx(14.0, abs=0.1)
    assert measured["recovery_rise"] == 2.0


def test_a_night_with_a_clock_change_is_measured_in_real_hours() -> None:
    # 28-29 March 2026: the clock goes forward at 2:00, so 21:00-07:00 is nine hours
    start = datetime(2026, 3, 28, 21, 0, tzinfo=TZ)
    end = datetime(2026, 3, 29, 7, 0, tzinfo=TZ)
    night = new_night(start, end, 22.0, 22.0, None)
    now = start.astimezone(UTC)
    while now < end:
        observe_night(night, now.astimezone(TZ), 21.0, 21.0, 30.0, 0.0, False, 0.3)
        now += STEP
    assert night["samples"] == 108
    assert finish_night(night)["measured"]["kelvin_hours"] == pytest.approx(9.0)


def test_a_night_stored_by_an_earlier_version_still_finishes() -> None:
    night = new_night(START, END, 22.0, 22.0, None)
    for key in ("predicted", "outdoor_planned", "outdoor_planned_source", "deficit_sum", "deficit_count"):
        del night[key]
    observe_night(night, START, 21.0, 20.0, 30.0, 0.0, False, 0.3)
    record = finish_night(night)
    assert record["predicted"] is None and record["outdoor_planned"] is None
    assert record["measured"]["kelvin_hours"] == pytest.approx(10.0)  # 1 K for the whole night, one sample


def _night(day: int, **changes) -> dict:
    """A finished night as finish_night records it."""
    start = datetime(2026, 1, day, 21, 0, tzinfo=TZ)
    planned = start + timedelta(hours=7.5)
    night = {
        "date": start.date().isoformat(),
        "depth": 2.0,
        "valid": True,
        "reason": None,
        "planned_recovery": planned.isoformat(),
        "recovery_start": planned.isoformat(),
        "outdoor": -2.0,
        "outdoor_planned": -3.0,
        "outdoor_planned_source": "forecast",
        "predicted": dict(PREDICTED),
        "measured": {"drop": 2.0, "kelvin_hours": 14.0, "recovery_hours": 2.0, "recovery_rise": 1.5, "recovery_bound": False},
    }
    return {**night, **changes}


def test_model_check_compares_predicted_and_measured() -> None:
    check = model_check([_night(10)])
    assert check["drop"] == {"nights": 1, "predicted": 1.5, "measured": 2.0, "error": 0.5, "mean_abs_error": 0.5}
    # the saving measured: 14 K*h at the 200 W/K the plan used
    assert check["saving_kwh"]["measured"] == 2.8
    assert check["saving_kwh"]["error"] == 0.3
    # the 1.5 K the house really rose, at the plan's 1 K/h
    assert check["recovery_hours"] == {
        "nights": 1, "predicted": 1.5, "measured": 2.0, "error": 0.5, "mean_abs_error": 0.5, "unfinished": 0
    }
    assert check["outdoor"]["error"] == 1.0
    assert check["newest_night"] == "2026-01-10"


def test_model_check_only_counts_what_was_predicted() -> None:
    def moved(day: int, minutes: int) -> str:
        return (datetime(2026, 1, day, 21, 0, tzinfo=TZ) + timedelta(hours=7.5, minutes=minutes)).isoformat()

    nights = [
        # the automation did not apply the setback, or another depth: only the forecast is checked
        _night(10, depth=0.0),
        _night(11, depth=1.5),
        # missing data: nothing is checked
        _night(12, valid=False, reason="missing"),
        # heating started 40 minutes late or early: the house cooled longer or shorter than predicted
        _night(13, recovery_start=moved(13, 40)),
        _night(14, recovery_start=moved(14, -40)),
        # no heating start found
        _night(15, recovery_start=None),
        # a window: not valid for the house, but the weather was still the weather
        _night(16, valid=False, reason="window", outdoor=-5.0),
        # planned without a forecast: the outdoor value is not a forecast to check
        _night(17, outdoor_planned_source="current", outdoor=10.0, predicted=None),
        # stored by an earlier version
        {"date": "2026-01-18", "depth": 2.0, "valid": True},
        # a guessed heat-up rate: the heat-up time says nothing about the model
        _night(19, predicted={**PREDICTED, "rate_learnt": False}),
        _night(20, measured={"drop": 1.0, "kelvin_hours": 10.0, "recovery_hours": 1.0, "recovery_rise": 1.0, "recovery_bound": False}),
    ]
    check = model_check(nights)
    assert check["drop"]["nights"] == 2 and check["drop"]["measured"] == 1.5
    assert check["saving_kwh"]["nights"] == 2
    assert check["recovery_hours"]["nights"] == 1 and check["recovery_hours"]["measured"] == 1.0
    # all but the night with missing data, the one planned without a forecast and the old one
    assert check["outdoor"]["nights"] == 8
    assert check["outdoor"]["measured"] == round((7 * -2.0 - 5.0) / 8, 2)
    assert check["newest_night"] == "2026-01-20"


def test_model_check_counts_an_unfinished_heat_up_and_keeps_the_last_nights() -> None:
    unfinished = {"drop": 2.0, "kelvin_hours": 14.0, "recovery_hours": 3.4, "recovery_rise": 1.2, "recovery_bound": True}
    nights = [_night(1, measured={**unfinished, "drop": 9.0})] + [_night(day) for day in range(2, 2 + CHECK_NIGHTS - 1)]
    nights.append(_night(20, measured=unfinished))
    check = model_check(nights)
    # the first night is pushed out of the last CHECK_NIGHTS
    assert check["drop"]["nights"] == CHECK_NIGHTS and check["drop"]["measured"] == 2.0
    assert check["recovery_hours"]["unfinished"] == 1
    assert check["recovery_hours"]["measured"] == round((2.0 * (CHECK_NIGHTS - 1) + 3.4) / CHECK_NIGHTS, 2)
    assert check["recovery_hours"]["predicted"] == round((1.5 * (CHECK_NIGHTS - 1) + 1.2) / CHECK_NIGHTS, 2)


def test_model_check_without_nights() -> None:
    assert model_check([]) == {
        "drop": None, "saving_kwh": None, "recovery_hours": None, "outdoor": None, "two_stage": None, "newest_night": None
    }


def test_night_prediction() -> None:
    option = SetbackOption(depth=2.0, lowest_temperature=20.4, saving_kwh=1.234, saving_cost=0.8, penalty_cost=0.1, recovery_hours=1.6)
    predicted = night_prediction(option, 22.0, 131.04, 1.0, 0.3, True)
    # warm again within the margin: 1.6 K - 0.3 K at 1 K/h
    assert predicted == {
        "cooling": "single", "depth": 2.0, "drop": 1.6, "saving_kwh": 1.234, "recovery_hours": 1.3, "ua": 131.0, "heat_up_rate": 1.0,
        "rate_learnt": True, "dead_time": None,
    }
    # with the two models of cooling: each one's drop and saving, so the check compares them
    two = SetbackOption(depth=2.0, lowest_temperature=20.1, saving_kwh=1.5, saving_cost=1.0, penalty_cost=0.1, recovery_hours=1.9)
    predicted = night_prediction(option, 22.0, 131.0, 1.0, 0.3, True, None, "single", {"single": option, "two_stage": two})
    assert (predicted["single"], predicted["two_stage"]) == (
        {"drop": 1.6, "kelvin_hours": 0.0, "saving_kwh": 1.234}, {"drop": 1.9, "kelvin_hours": 0.0, "saving_kwh": 1.5}
    )
    assert "two_stage" not in night_prediction(option, 22.0, 131.0, 1.0, 0.3, True, None, "single", {"two_stage": None})
    # after a learnt dead time
    assert night_prediction(option, 22.0, 131.0, 1.0, 0.3, True, 0.4)["recovery_hours"] == 1.7
    assert night_prediction(option, 22.0, 131.0, 0.0, 0.3, False)["recovery_hours"] is None


def _both(day: int, two_drop: float, two_hours: float, *, single: tuple[float, float] = (1.5, 12.5), cooling: str = "single", **changes) -> dict:
    """A checked night (2 K and 14 K*h measured, started at comfort) with both models' drop and degree hours."""
    predicted = {
        **PREDICTED,
        "cooling": cooling,
        "single": {"drop": single[0], "kelvin_hours": single[1], "saving_kwh": 2.5},
        "two_stage": {"drop": two_drop, "kelvin_hours": two_hours, "saving_kwh": 1.0},
    }
    measured = {"drop": 2.0, "kelvin_hours": 14.0, "recovery_hours": 2.0, "recovery_rise": 1.5, "recovery_bound": False, "start_offset": 0.0}
    return _night(day, predicted=predicted, measured={**measured, **changes.pop("measured", {})}, **changes)


def test_the_model_check_compares_the_two_models_of_cooling() -> None:
    # two nights where the two stages came closer: not enough yet
    nights = [_night(9), _both(10, 1.9, 13.5), _both(11, 1.9, 13.5)]
    check = model_check(nights)["two_stage"]
    assert check == {
        "nights": 2, "distinct_nights": 2, "drop_error": 0.1, "single_drop_error": 0.5,
        "kelvin_hours_error": 0.5, "single_kelvin_hours_error": 1.5, "better": False, "newest_night": "2026-01-11",
    }
    # the night stored before the two stages is not in it, a third one is enough
    assert model_check([*nights, _both(12, 1.9, 13.5)])["two_stage"]["better"] is True
    # the drop better but the degree hours worse: not used
    assert model_check([_both(day, 1.9, 16.0) for day in (10, 11, 12)])["two_stage"]["better"] is False
    # a plan from before the degree hours, or one without the other model, is not compared
    old = {**PREDICTED, "single": {"drop": 1.5, "saving_kwh": 2.5}, "two_stage": {"drop": 1.9, "saving_kwh": 2.7}}
    assert model_check([_night(10, predicted=old)])["two_stage"] is None
    # only nights that are checked count
    assert model_check([_both(day, 1.9, 13.5, depth=0.0) for day in (10, 11, 12)])["two_stage"] is None


def test_only_nights_that_tell_the_models_apart_decide() -> None:
    # both at the night setpoint all night: the same prediction, no evidence either way
    same = [_both(day, 1.5, 12.5) for day in (10, 11)]
    check = model_check([*same, _both(12, 1.9, 13.5)])["two_stage"]
    assert (check["nights"], check["distinct_nights"], check["better"]) == (3, 1, False)
    # a warm evening (0.5 K above where the house usually starts) favours the model that cools more: left out
    usual = [_both(day, 1.9, 13.5) for day in (10, 11, 12)]
    warm = _both(13, 3.0, 20.0, measured={"start_offset": 0.5})
    assert model_check([*usual, warm])["two_stage"]["nights"] == 3
    # sensors that read 0.6 K above the setpoints every night: that is where the house starts
    high = [_both(day, 1.9, 13.5, measured={"start_offset": 0.6}) for day in (10, 11, 12)]
    assert model_check(high)["two_stage"]["better"] is True
    # a night recorded before the start was: not compared
    old = _both(10, 1.9, 13.5)
    del old["measured"]["start_offset"]
    assert model_check([old])["two_stage"] is None


def test_the_two_stages_are_only_used_on_recent_nights() -> None:
    check = model_check([_both(day, 1.9, 13.5) for day in (10, 11, 12)])["two_stage"]
    assert (check["better"], check["newest_night"]) == (True, "2026-01-12")
    assert two_stage_in_use(check, datetime(2026, 2, 11, 12, tzinfo=TZ))
    # a plan that no longer sets back checks nothing: after 30 days the time constant again
    assert not two_stage_in_use(check, datetime(2026, 2, 12, 12, tzinfo=TZ))
    assert not two_stage_in_use({**check, "better": False}, datetime(2026, 1, 13, tzinfo=TZ))
    assert not two_stage_in_use(None, datetime(2026, 1, 13, tzinfo=TZ))


def test_switching_to_the_two_stages_takes_a_margin_staying_does_not() -> None:
    # 0.03 K closer: not enough to switch to them, enough to stay with them
    close = [_both(day, 1.53, 13.1, single=(1.5, 12.5)) for day in (10, 11, 12)]
    assert model_check(close)["two_stage"]["better"] is False
    staying = [_both(day, 1.53, 13.1, single=(1.5, 12.5), cooling="two_stage") for day in (10, 11, 12)]
    assert model_check(staying)["two_stage"]["better"] is True
    # predicting the drop worse: back to the single time constant
    worse = [_both(day, 1.45, 13.1, single=(1.5, 12.5), cooling="two_stage") for day in (10, 11, 12)]
    assert model_check(worse)["two_stage"]["better"] is False


def test_the_night_measures_where_it_started_against_comfort() -> None:
    night = new_night(START, END, 22.0, 22.4, "advice")
    observe_night(night, START, 22.4, 20.0, 30.0, 0.0, False, 0.3)
    assert finish_night(night)["measured"]["start_offset"] == 0.4


def test_the_learner_takes_the_prediction_from_the_plan() -> None:
    learner = HouseLearner(comfort=22.0)
    learner.night_plan = {
        "start": START.isoformat(), "end": END.isoformat(), "depth": 2.0, "mode": "advice",
        "recovery_start": (START + timedelta(hours=7.5)).isoformat(), "decided_at": START.isoformat(),
        "rate_learnt": True, "outdoor": -3.0, "outdoor_source": "forecast", "predicted": dict(PREDICTED),
    }
    learner.observe_night(START, (START, END), 22.0, 20.0, 30.0, -2.0, False, 0.3)
    assert learner.night["predicted"] == PREDICTED
    assert (learner.night["outdoor_planned"], learner.night["outdoor_planned_source"]) == (-3.0, "forecast")
    learner.observe_night(END + timedelta(hours=4), None, 22.0, 22.0, 30.0, -2.0, False, 0.3)
    assert learner.nights[-1]["predicted"] == PREDICTED


def test_a_plan_stored_by_the_previous_version_has_no_prediction() -> None:
    learner = HouseLearner(comfort=22.0)
    learner.night_plan = {
        "start": START.isoformat(), "end": END.isoformat(), "depth": 2.0, "mode": "advice",
        "recovery_start": (START + timedelta(hours=7.5)).isoformat(), "decided_at": START.isoformat(), "rate_learnt": True,
    }
    learner.observe_night(START, (START, END), 22.0, 20.0, 30.0, -2.0, False, 0.3)
    assert learner.night["predicted"] is None and learner.night["outdoor_planned"] is None
    learner.observe_night(END + timedelta(hours=4), None, 22.0, 22.0, 30.0, -2.0, False, 0.3)
    assert model_check(learner.nights)["drop"] is None


def _days(count: int, *, ua: float = 150.0, base: float = 10.0) -> list[tuple[date, float, float]]:
    first = date(2026, 1, 1)
    days = []
    for index in range(count):
        difference = 10.0 + index % 16
        days.append((first + timedelta(days=index), difference, ua * 24 / 1000 * difference + base))
    return days


def test_energy_check_predicts_each_day_from_the_days_before_it() -> None:
    check = energy_check(_days(40))
    assert check is not None
    assert (check["days"], check["first_day"], check["last_day"]) == (30, "2026-01-11", "2026-02-09")
    assert (check["error"], check["mean_abs_error"]) == (0.0, 0.0)
    assert check["predicted"] == check["measured"]


def test_energy_check_is_not_flattered_by_the_day_itself() -> None:
    days = _days(40)
    day, difference, energy = days[-1]
    days[-1] = (day, difference, energy + 30.0)
    check = energy_check(days)
    # the last day is predicted from the 39 before it, which lie on the line: the whole 30 kWh is its error
    assert check["error"] == 1.0 and check["mean_abs_error"] == 1.0
    # one wrongly booked day does not make the typical day look off
    assert check["median_abs_error"] == 0.0


def test_energy_check_needs_a_fit() -> None:
    assert energy_check([]) is None
    # a fit needs seven days: the first seven are never predicted
    assert energy_check(_days(7)) is None
    assert energy_check(_days(8))["days"] == 1
    # a day warmer inside than outside is not predicted
    assert energy_check(_days(8)[:7] + [(date(2026, 2, 1), 0.0, 10.0)]) is None


def test_energy_check_of_three_years_with_outliers_is_quick() -> None:
    import time

    days = [
        (day, difference, energy + (index * 7 % 5 - 2) * 1.5 + (40.0 if index % 97 == 0 else 0.0))
        for index, (day, difference, energy) in enumerate(_days(1100))
    ]
    started = time.perf_counter()
    check = energy_check(days)
    assert check["days"] == 30
    # in the executor, and only when the days change (about once a day)
    assert time.perf_counter() - started < 2.0
    assert check["median_abs_error"] <= check["mean_abs_error"]


def test_the_learner_gives_the_days_with_their_dates() -> None:
    house = HouseLearner()
    start = datetime(2026, 11, 1, 0, 0, tzinfo=TZ)
    for day in range(3):
        for step in range(288):
            house.add_sample(start + timedelta(days=day) + step * STEP, {"indoor": 21.0, "outdoor": 1.0 + day}, None)
    house.add_sample(start + timedelta(days=3), {"indoor": 21.0, "outdoor": 4.0}, None)
    house.add_meter_days({"2026-11-01": 60.0, "2026-11-02": 55.0})
    assert house.heat_loss_days() == [(date(2026, 11, 1), 20.0, 60.0), (date(2026, 11, 2), 19.0, 55.0)]
    assert house.heat_loss_samples() == [(20.0, 60.0), (19.0, 55.0)]


async def test_the_plan_stores_the_prediction_and_the_night_takes_it(hass: HomeAssistant, entry, freezer) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "manual_heat_loss_coefficient": 200.0})
    await _setup(hass, entry, freezer, _at(10, 18))
    coordinator = entry.runtime_data
    for room in coordinator.learner.rooms.values():
        room.time_constant = 30.0
    coordinator.learner.nights = [
        {"start": _at(day, 21).isoformat(), "end": _at(day + 1, 7).isoformat(), "depth": 1.0, "valid": True,
         "comfort_reached": True, "heat_up_rate": 1.0}
        for day in (5, 6, 7)
    ]
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    data = coordinator.data
    plan = coordinator.learner.night_plan
    assert plan["depth"] > 0
    option = next(option for option in data.setback_options if option.depth == plan["depth"])
    predicted = plan["predicted"]
    assert predicted["depth"] == plan["depth"]
    assert predicted["saving_kwh"] == option.saving_kwh
    assert predicted["drop"] == round(data.comfort - option.lowest_temperature, 2)
    assert predicted["recovery_hours"] == round(max(predicted["drop"] - 0.3, 0.0) / 1.0, 2)
    assert (predicted["ua"], predicted["heat_up_rate"], predicted["rate_learnt"]) == (200.0, 1.0, True)
    # the nights given here have no prediction yet; the meter has no days yet
    state = hass.states.get(SETBACK_SENSOR)
    assert state.attributes["model_check"]["drop"] is None
    assert hass.states.get("sensor.degree_dealer_heat_loss_coefficient").attributes["energy_check"] is None

    await _refresh(hass, entry, freezer, _at(10, 21, 5))
    night = coordinator.learner.night
    assert night["predicted"] == predicted
    assert (night["outdoor_planned"], night["outdoor_planned_source"]) == (plan["outdoor"], "current")


async def test_no_prediction_without_a_setback(hass: HomeAssistant, entry, freezer) -> None:
    # the model is not learnt (no heat loss coefficient): a test night has nothing to compare with
    await _setup(hass, entry, freezer, _at(10, 18))
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.degree_dealer_try_setbacks"}, blocking=True)
    await _refresh(hass, entry, freezer, _at(10, 20, 5))
    plan = entry.runtime_data.learner.night_plan
    assert plan["mode"] == "test" and plan["predicted"] is None


async def test_learning_again_keeps_the_prediction_of_the_night(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    await _setup(hass, entry, freezer, _at(11, 8))
    coordinator = entry.runtime_data
    planned = _at(11, 5, 30).isoformat()
    coordinator.learner.night = new_night(_at(10, 21), _at(11, 7), 22.0, 22.0, "advice", planned, True, dict(PREDICTED), -3.0, "forecast")

    async def replay(hass: HomeAssistant, coordinator) -> HouseLearner:  # type: ignore[no-untyped-def]
        return HouseLearner(comfort=22.0, night=new_night(_at(10, 21), _at(11, 7), 22.0, 22.0, None))

    monkeypatch.setattr("custom_components.degree_dealer.history.async_learn_from_history", replay)
    await coordinator.async_learn_from_history()
    night = coordinator.learner.night
    assert night["predicted"] == PREDICTED
    assert (night["outdoor_planned"], night["outdoor_planned_source"]) == (-3.0, "forecast")


async def test_the_dashboard_shows_the_model_check(hass: HomeAssistant) -> None:
    texts = load_texts("en")
    unfinished = {"drop": 2.0, "kelvin_hours": 14.0, "recovery_hours": 3.0, "recovery_rise": 1.5, "recovery_bound": True}
    check = model_check([_night(10), _night(11, measured=unfinished)])
    hass.states.async_set("sensor.test_setback", "2.0", {"mode": "advice", "model_check": check, "options": [], "missing": []})
    setback = dd._fill(SETBACK, texts, setback="sensor.test_setback", currency="DKK")
    rendered = Template(setback, hass).async_render(parse_result=False)
    for expected in (
        "| Model check: cooling | predicted 1.5 K, measured 2.0 K, ± 0.5 K (2 nights) |",
        "| Model check: saving | predicted 2.5 kWh, measured 2.8 kWh, ± 0.3 kWh (2 nights) |",
        "| Model check: heat-up time | predicted 1.5 h, measured 2.5 h, ± 1.0 h (2 nights, 1 not warm again) |",
        "| Model check: forecast | predicted -3.0 °C, measured -2.0 °C, ± 1.0 K (2 nights) |",
    ):
        assert expected in rendered, rendered
    assert texts["check_none"] not in rendered
    hass.states.async_set("sensor.test_setback", "2.0", {"mode": "advice", "model_check": model_check([]), "options": [], "missing": []})
    rendered = Template(setback, hass).async_render(parse_result=False)
    assert f"| Model check | {texts['check_none']} |" in rendered
    assert "Model check: cooling" not in rendered

    model = dd._fill(MODEL, texts, heat_loss="sensor.test_heat_loss", learning="sensor.test_days", tau="sensor.test_tau")
    hass.states.async_set("sensor.test_heat_loss", "150", {"source": "learnt", "energy_check": energy_check(_days(40))})
    rendered = Template(model, hass).async_render(parse_result=False)
    assert "| Model check: heat per day | predicted " in rendered and "± 0.0 kWh (30 days) |" in rendered
    days = _days(40)
    days[-1] = (days[-1][0], days[-1][1], days[-1][2] + 30.0)
    hass.states.async_set("sensor.test_heat_loss", "150", {"source": "learnt", "energy_check": energy_check(days)})
    # the typical day (median), not the mean dragged up by one wrongly booked day
    assert "± 0.0 kWh (30 days) |" in Template(model, hass).async_render(parse_result=False)
    hass.states.async_set("sensor.test_heat_loss", "150", {"source": "learnt", "energy_check": None})
    rendered = Template(model, hass).async_render(parse_result=False)
    assert "| Model check: heat per day | - |" in rendered


async def test_the_energy_check_is_worked_out_again_only_when_the_days_change(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    calls: list[int] = []

    import threading

    def counted(days, sun_days):  # type: ignore[no-untyped-def]
        # in the executor, not in the event loop
        assert threading.current_thread() is not threading.main_thread()
        calls.append(len(days))
        return energy_check(days, sun_days)

    monkeypatch.setattr("custom_components.degree_dealer.coordinator.coordinator.energy_check", counted)
    await _setup(hass, entry, freezer, _at(10, 12))
    coordinator = entry.runtime_data
    assert calls == [0]
    await _refresh(hass, entry, freezer, _at(10, 12, 5))
    assert calls == [0]
    days = _days(40)
    monkeypatch.setattr(coordinator.learner, "heat_loss_days", lambda lag=0: list(days))
    await _refresh(hass, entry, freezer, _at(10, 12, 10))
    assert calls == [0, 40]
    assert coordinator.data.energy_check["days"] == 30
    assert hass.states.get("sensor.degree_dealer_heat_loss_coefficient").attributes["energy_check"]["days"] == 30
    await _refresh(hass, entry, freezer, _at(10, 12, 15))
    assert calls == [0, 40]
    assert coordinator.data.energy_check["days"] == 30

    def failing(days, sun_days):  # type: ignore[no-untyped-def]
        raise ValueError("broken")

    # a failing check does not stop the update: no check is shown
    monkeypatch.setattr("custom_components.degree_dealer.coordinator.coordinator.energy_check", failing)
    days.append((date(2026, 2, 10), 12.0, 53.0))
    await _refresh(hass, entry, freezer, _at(10, 12, 20))
    assert coordinator.last_update_success
    assert coordinator.data.energy_check is None


def test_a_house_that_did_not_warm_up_at_all_counts_as_the_worst_case() -> None:
    cold = {"drop": 2.0, "kelvin_hours": 14.0, "recovery_hours": 3.4, "recovery_rise": 0.0, "recovery_bound": True}
    check = model_check([_night(10, measured=cold)])
    assert check["recovery_hours"] == {
        "nights": 1, "predicted": 0.0, "measured": 3.4, "error": 3.4, "mean_abs_error": 3.4, "unfinished": 1
    }


async def test_the_plan_cools_in_two_stages_once_they_predict_better(hass: HomeAssistant, entry, freezer) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, "manual_heat_loss_coefficient": 200.0})
    await _setup(hass, entry, freezer, _at(10, 18))
    coordinator = entry.runtime_data
    for room in coordinator.learner.rooms.values():
        room.time_constant = 30.0
        room.fast_drop, room.fast_drop_ratio, room.fast_time_constant, room.slow_time_constant = 1.0, 0.05, 1.0, 200.0
    heat_up = {"comfort_reached": True, "heat_up_rate": 1.0}
    coordinator.learner.nights = [{**_night(day), **heat_up, "start": _at(day, 21).isoformat(), "end": _at(day + 1, 7).isoformat()} for day in (5, 6, 7)]
    await _refresh(hass, entry, freezer, _at(10, 20, 30))
    data = coordinator.data
    # learnt, but not checked yet: the plan uses the time constant, the two stages are worked out alongside
    assert (data.two_stage_learnt, data.cooling_model) == (True, "single")
    assert data.setback_shadow and data.setback_shadow != data.setback_options
    plan = coordinator.learner.night_plan
    predicted = plan["predicted"]
    shadow = next(option for option in data.setback_shadow if option.depth == plan["depth"])
    assert predicted["cooling"] == "single"
    assert predicted["two_stage"] == {
        "drop": round(data.comfort - shadow.lowest_temperature, 2), "kelvin_hours": shadow.kelvin_hours, "saving_kwh": shadow.saving_kwh
    }
    option = next(option for option in data.setback_options if option.depth == plan["depth"])
    assert predicted["single"] == {"drop": predicted["drop"], "kelvin_hours": option.kelvin_hours, "saving_kwh": predicted["saving_kwh"]}
    # the fast drop tonight: 0.05 of the 22 K the house is above outdoor
    assert data.outdoor == 0.0
    state = hass.states.get(SETBACK_SENSOR)
    assert (state.attributes["cooling_model"], state.attributes["two_stage_learnt"]) == ("single", True)
    texts = load_texts("en")
    rendered = Template(dd._fill(SETBACK, texts, setback=SETBACK_SENSOR, currency="DKK"), hass).async_render(parse_result=False)
    assert "| Cooling in the plan | one time constant (two stages checked alongside) |" in rendered, rendered

    # three checked nights in which the two stages came closer: the plan uses them, the time constant alongside.
    # With only the slow stage saving no setback pays: a test night still records both predictions
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.degree_dealer_try_setbacks"}, blocking=True)
    await hass.async_block_till_done()
    coordinator.learner.night_plan = None
    coordinator.learner.nights = [
        {**_both(day, 1.9, 13.5), **heat_up, "start": _at(day, 21).isoformat(), "end": _at(day + 1, 7).isoformat()} for day in (5, 6, 7)
    ]
    await _refresh(hass, entry, freezer, _at(10, 20, 35))
    data = coordinator.data
    assert data.model_check["two_stage"]["better"] is True
    assert data.cooling_model == "two_stage"
    assert data.setback_options != data.setback_shadow
    assert all(
        two.saving_kwh < one.saving_kwh for two, one in zip(data.setback_options, data.setback_shadow, strict=True) if two.depth == one.depth
    )
    assert coordinator.learner.night_plan["mode"] == "test"
    predicted = coordinator.learner.night_plan["predicted"]
    assert predicted["cooling"] == "two_stage" and predicted["two_stage"]["drop"] == predicted["drop"]
    assert "single" in predicted
    rendered = Template(dd._fill(SETBACK, texts, setback=SETBACK_SENSOR, currency="DKK"), hass).async_render(parse_result=False)
    assert "| Cooling in the plan | two stages (fast drop, slow time constant) |" in rendered, rendered
    assert "| Model check: two stages | ± 0.1 K, ± 0.5 K·h; one time constant ± 0.5 K, ± 1.5 K·h (3/3 nights) |" in rendered, rendered

    # the nights since show the two stages predicting worse: back to the time constant
    coordinator.learner.night_plan = None
    coordinator.learner.nights = [
        {**_both(day, 1.0, 9.0, cooling="two_stage"), **heat_up, "start": _at(day, 21).isoformat(), "end": _at(day + 1, 7).isoformat()}
        for day in (5, 6, 7)
    ]
    await _refresh(hass, entry, freezer, _at(10, 20, 40))
    assert (coordinator.data.model_check["two_stage"]["better"], coordinator.data.cooling_model) == (False, "single")
