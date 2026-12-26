"""The night curve: the predicted room temperature of a setback, kept with the night plan."""
from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from custom_components.degree_dealer.coordinator import _night_curve
from custom_components.degree_dealer.learning import HouseLearner, _night_plan
from custom_components.degree_dealer.model import ReturnTariff, SetbackInputs, simulate_setback
from custom_components.degree_dealer.nights import finish_night, new_night

TZ = ZoneInfo("Europe/Copenhagen")
START = datetime(2026, 1, 10, 22, 0, tzinfo=TZ)
END = datetime(2026, 1, 11, 6, 0, tzinfo=TZ)


def _inputs(**overrides: object) -> SetbackInputs:
    values = {
        "comfort": 21.0,
        "outdoor": 0.0,
        "hours": 8.0,
        "ua": 200.0,
        "time_constant": 40.0,
        "heat_up_rate": 1.0,
        "heat_price": 0.75,
        "return_penalty": 0.0,
        "recovery_return_rise": 3.0,
        "min_room_temperature": 16.0,
    }
    values.update(overrides)
    return SetbackInputs(**values)


TWO_STAGE = {"fast_drop": 1.0, "fast_time_constant": 0.5, "slow_time_constant": 60.0}


@pytest.mark.parametrize(
    "inputs",
    [
        _inputs(),
        _inputs(hours=7.25, tariff=ReturnTariff(39.0, 39.3, 0.01), year_kwh=900.0, dead_time=0.5),
        _inputs(**TWO_STAGE),
    ],
)
def test_the_results_do_not_change_when_the_curve_is_asked_for(inputs: SetbackInputs) -> None:
    for depth in (1.0, 2.0, 3.5):
        plain = simulate_setback(inputs, depth)
        curve: list[tuple[float, float]] = []
        assert simulate_setback(inputs, depth, curve) == plain
        assert curve
        # the curve samples every half hour: its lowest point is the lowest or a little above it
        assert min(temperature for _, temperature in curve) >= plain.lowest_temperature - 0.01


def test_curve_every_half_hour_from_the_window_start_to_its_end() -> None:
    curve: list[tuple[float, float]] = []
    simulate_setback(_inputs(hours=8.0), 2.0, curve)
    assert [hours for hours, _ in curve] == [i * 0.5 for i in range(17)]
    assert curve[0] == (0.0, 21.0)


def test_curve_ends_at_the_window_end_when_it_is_not_on_a_half_hour() -> None:
    curve: list[tuple[float, float]] = []
    simulate_setback(_inputs(hours=7.25), 2.0, curve)
    assert [hours for hours, _ in curve][-3:] == [6.5, 7.0, 7.25]


def test_curve_has_at_most_about_25_points_for_a_long_night() -> None:
    curve: list[tuple[float, float]] = []
    simulate_setback(_inputs(hours=12.0), 2.0, curve)
    assert len(curve) <= 25


def test_curve_cools_and_is_back_at_comfort_at_the_end() -> None:
    curve: list[tuple[float, float]] = []
    simulate_setback(_inputs(hours=8.0), 2.0, curve)
    temperatures = [temperature for _, temperature in curve]
    lowest = temperatures.index(min(temperatures))
    assert lowest < len(temperatures) - 1
    assert temperatures[lowest] < 21.0
    assert temperatures[-1] == pytest.approx(21.0, abs=0.01)


def test_curve_points_carry_the_real_time_with_offset_across_the_clock_change() -> None:
    # 28 March 2026, 22:00 CET to 29 March 06:00 CEST: the clocks go forward at 02:00 (7 real hours)
    start = datetime(2026, 3, 28, 22, 0, tzinfo=TZ)
    end = datetime(2026, 3, 29, 6, 0, tzinfo=TZ)
    # real hours: the wall clock says 8 (same zone), the clock change makes the night 7
    hours = (end.astimezone(UTC) - start.astimezone(UTC)).total_seconds() / 3600
    assert hours == 7.0
    curve = _night_curve(_inputs(hours=hours), (start, end), 2.0)
    assert curve is not None
    times = [datetime.fromisoformat(point[0]) for point in curve]
    # every point has its offset, and is the real time after the start (compared as instants: the
    # local zone shown is Home Assistant's, not the window's)
    assert all(time.utcoffset() is not None for time in times)
    assert all(isinstance(point[1], float) for point in curve)
    start_utc = start.astimezone(UTC)
    hours_from_start = [(time.astimezone(UTC) - start_utc).total_seconds() / 3600 for time in times]
    assert hours_from_start == pytest.approx([i * 0.5 for i in range(len(times))])
    assert times[-1].astimezone(UTC) == end.astimezone(UTC)
    # 4 real hours after 22:00 CET is 03:00 CEST: the wall clock skips 02:00
    assert times[8] == datetime(2026, 3, 29, 1, 0, tzinfo=UTC)


def test_no_curve_without_a_depth_or_the_model() -> None:
    assert _night_curve(_inputs(), (START, END), 0.0) is None
    assert _night_curve(None, (START, END), 2.0) is None


def test_a_finished_night_keeps_the_curve_it_was_planned_with() -> None:
    curve = [["2026-01-10T22:00:00+01:00", 21.0], ["2026-01-10T22:30:00+01:00", 20.5]]
    night = new_night(START, END, 21.0, 21.0, "advice", None, True, curve=curve)
    assert finish_night(night)["curve"] == curve
    assert finish_night(new_night(START, END, 21.0, 21.0, "advice", None, True))["curve"] is None


def test_only_the_newest_night_keeps_its_curve() -> None:
    learner = HouseLearner()
    old = {"start": "2026-01-09T22:00:00+01:00", "depth": 2.0, "curve": [["2026-01-09T22:00:00+01:00", 21.0]]}
    learner.nights = [old]
    learner.night = new_night(START, END, 21.0, 21.0, "advice", None, True, curve=[["2026-01-10T22:00:00+01:00", 21.0]])
    learner._finish_night()
    assert learner.nights[-1]["curve"] == [["2026-01-10T22:00:00+01:00", 21.0]]
    assert "curve" not in learner.nights[0]


def test_a_plan_stored_without_a_curve_loads_and_its_night_has_none() -> None:
    old_plan = {
        "start": START.isoformat(),
        "end": END.isoformat(),
        "depth": 2.0,
        "mode": "advice",
        "recovery_start": "2026-01-11T04:00:00+01:00",
        "decided_at": "2026-01-10T21:00:00+01:00",
    }
    assert _night_plan(old_plan) == old_plan
    learner = HouseLearner.from_dict({**HouseLearner().to_dict(), "night_plan": old_plan})
    assert learner.night_plan is not None and learner.night_plan.get("curve") is None
    curve = [["2026-01-10T22:00:00+01:00", 21.0]]
    with_curve = HouseLearner.from_dict({**HouseLearner().to_dict(), "night_plan": {**old_plan, "curve": curve}})
    assert with_curve.night_plan is not None and with_curve.night_plan["curve"] == curve
