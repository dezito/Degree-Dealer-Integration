"""Night records and the setback plan (pure functions)."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.degree_dealer.model import recent_window, recovery_lead
from custom_components.degree_dealer.nights import (
    NIGHTS_MAX,
    NIGHTS_WITHOUT_SETBACK_MAX,
    TEST_MIN_COOLING_HOURS,
    choose_test_depth,
    comfort_cap,
    depth_cap,
    depth_counts,
    finish_night,
    finished_tests,
    house_sample,
    learnt_heat_up,
    learnt_return_rise,
    merge_nights,
    new_night,
    observe_night,
    recoverable_depth,
    recovery_start,
    start_rooms,
    trim_nights,
)

TZ = ZoneInfo("Europe/Copenhagen")
START = datetime(2026, 1, 10, 21, 0, tzinfo=TZ)
END = datetime(2026, 1, 11, 7, 0, tzinfo=TZ)
MARGIN = 0.3


PLANNED = "planned"


def _run(
    depth: float,
    recovery_hour: float | None,
    warm_hour: float | None,
    *,
    rise: float = 5.0,
    window_at=None,
    drop_samples=0,
    gap: tuple[float, float] | None = None,
    planned=PLANNED,
    return_gap: tuple[float, float] | None = None,
    rate_learnt: bool | None = True,
    outdoor_until: float | None = None,
):
    """A night at 22 °C comfort, the setpoint down by depth, back up at recovery_hour after start.

    The plan said heating starts at recovery_hour unless planned is given; samples every 5 minutes.
    """
    if planned == PLANNED:
        planned = (START + timedelta(hours=recovery_hour)).isoformat() if recovery_hour is not None else None
    night = new_night(START, END, 22.0, 22.0, "test", planned, rate_learnt)
    step = timedelta(minutes=5)
    now = START
    i = 0
    while now < END + timedelta(hours=1):
        hours = (now - START).total_seconds() / 3600
        if gap is not None and gap[0] <= hours < gap[1]:
            now += step
            continue
        recovered = recovery_hour is not None and hours >= recovery_hour
        setpoint = 22.0 if recovered else 22.0 - depth
        warm = warm_hour is not None and hours >= warm_hour
        indoor = 22.0 if warm else 22.0 - depth * min(hours / 5, 1.0)
        ret = 30.0 + rise if recovered else 30.0
        if return_gap is not None and return_gap[0] <= hours < return_gap[1]:
            ret = None
        missing = i < drop_samples
        observe_night(
            night,
            now,
            None if missing else indoor,
            setpoint,
            ret,
            2.0 if outdoor_until is None or hours < outdoor_until else None,
            window_at is not None and abs(hours - window_at) < 0.01,
            MARGIN,
        )
        now += step
        i += 1
    return finish_night(night)


def test_finished_night_records_depth_recovery_and_return_rise():
    record = _run(2.0, 8.0, 9.0)
    assert record["valid"] is True
    assert record["depth"] == 2.0
    assert record["lowest"] == 20.0
    assert record["drop"] == 2.0
    assert record["recovery_start"] == (START + timedelta(hours=8)).isoformat()
    assert record["comfort_reached"] is True
    assert record["return_rise"] == 5.0
    assert record["outdoor"] == 2.0
    assert record["date"] == "2026-01-10"


def test_the_outdoor_temperature_of_part_of_a_night_is_not_the_nights():
    # a 10 hour night (120 samples): the outdoor value lost after 8 hours still covers 80 % of it
    assert _run(2.0, 8.0, 9.0, outdoor_until=8.0)["outdoor"] == 2.0
    # lost after 7.5 hours, or after 5 (a weather entity that stopped): not the night's
    for until in (7.5, 5.0):
        record = _run(2.0, 8.0, 9.0, outdoor_until=until)
        assert (record["outdoor"], record["valid"]) == (None, True)
    # counted against the night's length: two hours missing (still a valid night) and the outdoor
    # value lost after 8 hours leaves it 60 % of the night
    record = _run(2.0, 8.0, 9.0, gap=(2.0, 4.0), outdoor_until=8.0)
    assert (record["outdoor"], record["valid"]) == (None, True)


def test_comfort_missed_when_room_is_late():
    record = _run(2.0, 8.0, 10.5)
    assert record["comfort_reached"] is False


def test_recovery_without_a_plan_or_later_than_planned_is_not_judged():
    # the owner's own schedule switches back at the end: late by design, not a miss
    record = _run(2.0, 10.0, 11.0, planned=None)
    assert record["recovery_start"] == END.isoformat()
    assert record["comfort_reached"] is None
    # a few minutes before the end, but an hour after the plan said
    planned = (START + timedelta(hours=8.9)).isoformat()
    assert _run(2.0, 9.9, 11.0, planned=planned)["comfort_reached"] is None
    # within the slack of the plan: judged
    assert _run(2.0, 9.15, 11.0, planned=planned)["comfort_reached"] is False


def test_a_plan_on_a_guessed_heat_up_rate_is_not_judged():
    # the guess, not the depth, made it late; capping the depth for it would stop the setbacks
    # that measure the rate
    assert _run(2.0, 8.0, 11.0)["comfort_reached"] is False
    assert _run(2.0, 8.0, 11.0, rate_learnt=False)["comfort_reached"] is None
    assert _run(2.0, 8.0, 11.0, rate_learnt=None)["comfort_reached"] is None  # an earlier version's


def test_recovery_earlier_than_planned_is_not_judged():
    # switched back by hand two hours early: warm by design, not a verdict on the depth
    planned = (START + timedelta(hours=8)).isoformat()
    assert _run(2.0, 6.0, 7.0, planned=planned)["comfort_reached"] is None


def test_return_rise_needs_the_house_warm_again():
    assert _run(2.0, 8.0, None)["return_rise"] is None
    # a window opened after the verdict but before the house is warm cuts the peak
    record = _run(2.0, 8.0, 11.0, window_at=10.5)
    assert record["comfort_reached"] is False
    assert record["return_rise"] is None


def test_comfort_target_is_not_above_comfort():
    # a warm evening (house above comfort at the start) does not make the morning a miss
    night = new_night(START, END, 21.0, 22.5, "test", (START + timedelta(hours=8)).isoformat(), True)
    now = START
    while now < END + timedelta(hours=1):
        hours = (now - START).total_seconds() / 3600
        recovered = hours >= 8
        indoor = 21.0 if hours >= 9 else 20.0
        observe_night(night, now, indoor, 21.0 if recovered else 19.0, 30.0, 2.0, False, MARGIN)
        now += timedelta(minutes=5)
    assert finish_night(night)["comfort_reached"] is True



def test_a_morning_kept_cooler_than_the_evening_is_judged_against_its_setpoint():
    # 23 °C in the evening, 22 °C in the morning: warm again at 22 less the margin
    night = new_night(START, END, 23.0, 23.0, "test", (START + timedelta(hours=8)).isoformat(), True)
    now = START
    while now < END + timedelta(hours=1):
        hours = (now - START).total_seconds() / 3600
        indoor = 21.8 if hours >= 9 else 21.0
        observe_night(night, now, indoor, 22.0 if hours >= 8 else 21.0, 30.0, 2.0, False, MARGIN)
        now += timedelta(minutes=5)
    record = finish_night(night)
    assert (record["comfort_reached"], record["setpoint_morning"]) == (True, 22.0)
    assert record["comfort_at"] == (START + timedelta(hours=9)).isoformat()


@pytest.mark.parametrize(("shift", "reached"), [(0.0, True), (1.0, False)])
def test_a_gradual_heat_up_is_warm_again_only_at_its_last_step(shift: float, reached: bool):
    """Steps of 0.5 K every half hour, each reached at once: warm again at the last one, not the
    first. Steps that end after the night are a miss."""
    first = 8.0 + shift
    night = new_night(START, END, 22.0, 22.0, "test", (START + timedelta(hours=first)).isoformat(), True)
    now = START
    while now < END + timedelta(hours=3):
        hours = (now - START).total_seconds() / 3600
        steps = 0 if hours < first else min(int((hours - first) / 0.5) + 1, 4)
        setpoint = 20.0 + 0.5 * steps
        indoor = 20.0 if not steps else setpoint - 0.1
        observe_night(night, now, indoor, setpoint, 30.0, 2.0, False, MARGIN)
        now += timedelta(minutes=5)
    record = finish_night(night)
    assert record["comfort_at"] == (START + timedelta(hours=first + 1.5)).isoformat()
    assert (record["comfort_reached"], record["setpoint_morning"]) == (reached, 22.0)


def test_a_morning_at_or_above_the_comfort_keeps_the_comfort_target():
    # back to 23 °C after a 22 °C evening: the target stays where the house started
    night = new_night(START, END, 22.0, 22.0, "test", (START + timedelta(hours=8)).isoformat(), True)
    now = START
    while now < END + timedelta(hours=1):
        hours = (now - START).total_seconds() / 3600
        indoor = 21.8 if hours >= 9 else 20.0
        observe_night(night, now, indoor, 23.0 if hours >= 8 else 20.0, 30.0, 2.0, False, MARGIN)
        now += timedelta(minutes=5)
    record = finish_night(night)
    assert (record["comfort_reached"], record["setpoint_morning"]) == (True, 23.0)
    assert record["comfort_at"] == (START + timedelta(hours=9)).isoformat()


def test_a_gap_in_the_samples_makes_the_night_invalid():
    # a restart or an outage of three hours: not a valid night for the depth counts
    assert _run(2.0, 8.0, 9.0, gap=(2.0, 5.0))["reason"] == "missing"
    assert _run(2.0, 8.0, 9.0, gap=(2.0, 3.0))["valid"] is True


def test_return_rise_needs_return_samples():
    # the return sensor away during the recovery: no rise, but the night is still valid
    record = _run(2.0, 8.0, 9.0, return_gap=(7.5, 11.0))
    assert record["valid"] is True
    assert record["return_rise"] is None


def test_no_setback_records_no_recovery():
    record = _run(0.0, 8.0, None)
    assert record["depth"] == 0.0
    assert record["recovery_start"] is None
    assert record["comfort_reached"] is None
    assert record["return_rise"] is None


def test_open_window_makes_the_night_invalid():
    assert _run(2.0, 8.0, 9.0, window_at=3.0)["reason"] == "window"


def test_open_window_after_comfort_is_ignored():
    record = _run(2.0, 8.0, 9.0, window_at=9.5)
    assert record["valid"] is True
    # but the return peak is not taken from it
    assert record["return_rise"] == 5.0


def test_open_window_after_the_verdict_keeps_a_cold_morning():
    # not warm by 07:15; airing at 07:30 must not hide the miss
    record = _run(2.0, 8.0, 11.0, window_at=10.5)
    assert record["valid"] is True
    assert record["comfort_reached"] is False


def test_many_missing_samples_make_the_night_invalid():
    # 120 samples in the night, 30 missing: over 20 %
    assert _run(2.0, 8.0, 9.0, drop_samples=30)["reason"] == "missing"
    assert _run(2.0, 8.0, 9.0, drop_samples=10)["valid"] is True


def _record(depth, comfort_reached=True, valid=True, rise=None, drop=2.0):
    return {
        "depth": depth,
        "comfort_reached": comfort_reached,
        "valid": valid,
        "return_rise": rise,
        "drop": drop,
        "recovery_start": "2026-01-11T04:30:00+01:00",
    }


def test_depth_counts_use_valid_nights_within_tolerance():
    nights = [_record(1.0), _record(1.2), _record(2.0, valid=False), _record(2.4), _record(3.0)]
    assert depth_counts(nights) == {1.0: 2, 2.0: 0, 3.0: 1}


def test_choose_test_depth_takes_fewest_then_shallowest_and_respects_cap():
    assert choose_test_depth([], 3.0) == 1.0
    nights = [_record(1.0)] * 3 + [_record(2.0)]
    assert choose_test_depth(nights, 3.0) == 3.0
    assert choose_test_depth(nights, 2.5) == 2.0
    full = [_record(depth) for depth in (1.0, 2.0, 3.0) for _ in range(3)]
    assert choose_test_depth(full, 3.0) is None
    assert choose_test_depth([], 0.5) is None


def test_test_depths_go_up_step_by_step_and_stop_at_the_first_limit():
    # 1 K first; 2 K only once a 1 K night was warm in time
    assert choose_test_depth([_record(1.0, None)], 3.0) == 1.0
    assert choose_test_depth([_record(1.0)], 3.0) == 2.0
    # 3 K not before 2 K went well, however few nights 3 K has
    assert choose_test_depth([_record(1.0)] * 3 + [_record(2.0, None)], 3.0) == 2.0
    assert choose_test_depth([_record(1.0)] * 3 + [_record(2.0)], 3.0) == 3.0
    # mornings not judged (the owner's automation): all of a depth's nights without a cold one let the next one up
    assert choose_test_depth([_record(1.0, None)] * 2, 3.0) == 1.0
    assert choose_test_depth([_record(1.0, None)] * 3, 3.0) == 2.0
    # the model's rule (user decision): a depth closes the deeper ones once at least half of two or more judged nights
    # at it were cold in the morning; until then the depth itself is tried again
    cold = [_record(1.0)] * 3 + [_record(2.0, False)]
    assert choose_test_depth(cold, 3.0) == 2.0
    # one of two: nothing deeper, and comfort_cap (the cap the coordinator passes) holds back the depth itself
    assert choose_test_depth(cold + [_record(2.0)], 3.0) == 2.0
    assert choose_test_depth(cold + [_record(2.0)], comfort_cap(cold + [_record(2.0)], 3.0)) is None
    assert choose_test_depth(cold + [_record(2.0)] * 2, 3.0) == 3.0  # one of three
    assert choose_test_depth(cold + [_record(2.0, False), _record(2.0)] * 2, 3.0) is None  # three of five
    # one cold morning among many warm ones at 1 K does not stop the tests
    assert choose_test_depth([_record(1.0)] * 26 + [_record(1.0, False)], 3.0) == 2.0
    # a cold morning and the rest not judged: not known to go well, nothing deeper
    assert choose_test_depth([_record(1.0, False), _record(1.0, None), _record(1.0, None)], 3.0) is None
    # an invalid night tells nothing
    assert choose_test_depth([_record(1.0, False, valid=False), _record(1.0)], 3.0) == 2.0
    # the first depth the model says loses money (a learnt return rise): no test from there on
    assert choose_test_depth([_record(1.0)] * 3, 3.0, losing=2.0) is None
    assert choose_test_depth([_record(1.0)], 3.0, losing=1.5) == 1.0
    assert choose_test_depth([_record(1.0)] * 3 + [_record(2.0)] * 3, 3.0, losing=3.0) is None
    assert choose_test_depth([], 3.0, losing=1.0) is None


def test_tests_are_finished_only_when_nothing_is_left_within_the_owners_settings():
    full = [_record(depth) for depth in (1.0, 2.0, 3.0) for _ in range(3)]
    assert finished_tests(full, 3.0)
    assert not finished_tests(full[:-1], 3.0)  # 3 K has two of its three nights
    assert not finished_tests([], 3.0)
    # the largest setback (or the lowest room temperature) leaves 3 K out: done after 1 and 2 K
    assert finished_tests(full[:6], 2.5)
    assert finished_tests([], 0.5)  # nothing can be tried at all
    # stopped at a depth that kept missing comfort: nothing deeper, and comfort_cap holds the depth itself back
    cold = [_record(1.0)] * 3 + [_record(2.0, False), _record(2.0)]
    assert choose_test_depth(cold, 3.0) == 2.0
    assert finished_tests(cold, 3.0)
    # a cold morning among warm ones at 1 K: 2 K still comes
    assert not finished_tests([_record(1.0)] * 26 + [_record(1.0, False)], 3.0)
    # a depth that loses money is no end: it may pay on a colder night
    assert choose_test_depth([_record(1.0)] * 3, 3.0, losing=2.0) is None
    assert not finished_tests([_record(1.0)] * 3, 3.0)


def test_comfort_cap_lowers_below_a_depth_that_keeps_missing():
    assert comfort_cap([_record(3.0, False)], 3.0) == 3.0  # one night is not enough
    nights = [_record(3.0, False), _record(3.0, True), _record(2.0), _record(2.0)]
    assert comfort_cap(nights, 3.0) == 2.5
    # the shallowest failing depth wins, and the cap never rises
    nights += [_record(2.0, False), _record(2.0, False)]
    assert comfort_cap(nights, 3.0) == 1.5
    assert comfort_cap(nights, 1.0) == 1.0
    # unjudged nights (owner's old automation) do not count
    assert comfort_cap([_record(2.0, None)] * 4, 3.0) == 3.0
    # a real depth that is not a half degree: the cap is still in half degrees
    assert comfort_cap([_record(2.4, False)] * 2, 3.0) == 1.5


def test_learnt_return_rise_needs_five_nights_that_really_cooled():
    nights = [_record(2.0, rise=r) for r in (2.0, 3.0, 4.0, 5.0)]
    assert learnt_return_rise(nights, 3.0) is None
    nights.append(_record(2.0, rise=0.0, drop=0.3))  # the house hardly cooled (a mild night): ignored
    assert learnt_return_rise(nights, 3.0) is None
    nights.append(_record(2.0, rise=6.0))
    assert learnt_return_rise(nights, 3.0) == 5.5
    # until ten nights it can only raise the configured rise
    assert learnt_return_rise(nights, 6.0) == 6.0


def test_learnt_return_rise_has_a_floor():
    nights = [_record(2.0, rise=0.1) for _ in range(10)]
    assert learnt_return_rise(nights, 3.0) == 0.5


def test_depth_cap_in_half_degrees():
    assert depth_cap(22.0, 19.0, 4.0) == 3.0
    assert depth_cap(22.0, 20.3, 4.0) == 1.5
    assert depth_cap(22.0, 21.0, 0.8) == 0.5
    assert depth_cap(22.0, 23.0, 4.0) == 0.0
    # a smoothed comfort just under 21 °C still allows 3 K above 18 °C
    assert depth_cap(20.9999, 18.0, 4.0) == 3.0
    # but the lowest room temperature is never passed, not even by a rounding (a mould limit)
    assert depth_cap(21.0, 18.004, 4.0) == 2.5
    assert depth_cap(21.0001, 18.004, 4.0) == 2.5
    # a float a little under a half degree is that half degree
    assert 18.4 - 15.4 < 3.0 and depth_cap(18.4, 15.4, 4.0) == 3.0


def test_the_recoverable_depth_is_never_rounded_up():
    # 2.996 K of heating time: 2.5 K, not 3
    end = START + timedelta(hours=10)
    rate = 2.996 / (10 - recovery_lead(None) - TEST_MIN_COOLING_HOURS)
    assert recoverable_depth(START, end, rate) == 2.5
    assert recoverable_depth(START, end, 3.0 / (10 - recovery_lead(None) - TEST_MIN_COOLING_HOURS)) == 3.0


def test_recovery_start_is_conservative_and_inside_the_window():
    assert recovery_start(START, END, 2.0, 1.0) == END - timedelta(hours=2, minutes=30)
    # cannot be recovered within the night: no setback
    assert recovery_start(START, END, 30.0, 1.0) is None
    assert recovery_start(START, END, 0.0, 1.0) is None
    assert recovery_start(START, END, 2.0, 0.0) is None


def test_recoverable_test_depth_leaves_time_to_cool():
    # 10 h night: 30 minutes margin and two hours of cooling leave 7.5 h of heating
    assert recoverable_depth(START, END, 1.0) == 7.5
    assert recoverable_depth(START, END, 0.3) == 2.0
    assert recoverable_depth(START, END, 0.0) == 0.0


def test_nights_without_a_setback_do_not_push_out_the_setbacks():
    setbacks = [{"start": f"s{i}", "depth": 2.0} for i in range(NIGHTS_MAX)]
    others = [{"start": f"o{i}", "depth": 0.0} for i in range(30)]
    kept = trim_nights(setbacks + others)
    assert kept == setbacks + others[-NIGHTS_WITHOUT_SETBACK_MAX:]


def test_merge_keeps_the_recorded_verdict_and_adds_missing_nights():
    recorded = {"start": datetime(2026, 1, 9, 21, tzinfo=TZ).isoformat(), "depth": 2.0, "comfort_reached": False}
    replayed_same = {**recorded, "comfort_reached": None}
    replayed_new = {"start": datetime(2026, 1, 8, 21, tzinfo=TZ).isoformat(), "depth": 1.0, "comfort_reached": None}
    assert merge_nights([recorded], [replayed_new, replayed_same]) == [replayed_new, recorded]
    # after the night window moved, the replay's record of the same night has another start
    moved = {**replayed_same, "start": datetime(2026, 1, 9, 22, tzinfo=TZ).isoformat(), "date": "2026-01-09"}
    assert merge_nights([{**recorded, "date": "2026-01-09"}], [moved]) == [{**recorded, "date": "2026-01-09"}]


def test_merge_matches_a_night_whose_start_moved_past_midnight():
    kept = {
        "start": datetime(2026, 1, 9, 23, 30, tzinfo=TZ).isoformat(),
        "end": datetime(2026, 1, 10, 7, 0, tzinfo=TZ).isoformat(),
        "depth": 2.0,
        "comfort_reached": False,
    }
    moved = {
        "start": datetime(2026, 1, 10, 0, 30, tzinfo=TZ).isoformat(),
        "end": datetime(2026, 1, 10, 7, 0, tzinfo=TZ).isoformat(),
        "depth": 2.0,
        "comfort_reached": None,
    }
    following = {
        "start": datetime(2026, 1, 11, 0, 30, tzinfo=TZ).isoformat(),
        "end": datetime(2026, 1, 11, 7, 0, tzinfo=TZ).isoformat(),
        "depth": 2.0,
    }
    assert merge_nights([kept], [moved, following]) == [kept, following]


def test_recovery_start_on_the_night_of_the_clock_change():
    # 21:00 CET to 07:00 CEST is nine real hours: 6 K at 1 K/h plus 30 minutes leaves 2.5 hours
    start = datetime(2026, 3, 28, 21, 0, tzinfo=TZ)
    end = datetime(2026, 3, 29, 7, 0, tzinfo=TZ)
    recovery = recovery_start(start, end, 6.0, 1.0)
    assert recovery == datetime(2026, 3, 28, 23, 30, tzinfo=TZ)


def test_recent_window_over_midnight_and_tail():
    from datetime import time

    tail = timedelta(hours=3)
    evening = datetime(2026, 1, 10, 22, 0, tzinfo=TZ)
    assert recent_window(evening, time(21), time(7), tail) == (START, END)
    morning = datetime(2026, 1, 11, 9, 0, tzinfo=TZ)
    assert recent_window(morning, time(21), time(7), tail) == (START, END)
    afternoon = datetime(2026, 1, 11, 15, 0, tzinfo=TZ)
    assert recent_window(afternoon, time(21), time(7), tail) is None


def test_recovery_gives_the_heat_up_rate_of_the_house():
    # 20 °C when heating starts at 05:00, warm (22 °C) at 06:00: 2 K/h
    record = _run(2.0, 8.0, 9.0)
    assert record["heat_up_rate"] == 2.0
    assert record["heat_up_rate_bound"] is False
    # with or without a plan: the owner's own schedule teaches it too
    assert _run(2.0, 9.5, 10.75, planned=None)["heat_up_rate"] == pytest.approx(2 / 1.25, abs=0.001)


def _slow(recovery_hour: float, per_hour: float) -> dict:
    """From 20 °C, heating from recovery_hour at per_hour, watched until an hour after the end."""
    night = new_night(START, END, 22.0, 22.0, None)
    now = START
    while now < END + timedelta(hours=1):
        hours = (now - START).total_seconds() / 3600
        up = hours >= recovery_hour
        indoor = 20.0 + per_hour * (hours - recovery_hour) if up else 20.0
        observe_night(night, now, indoor, 22.0 if up else 20.0, 30.0, 2.0, False, MARGIN)
        now += timedelta(minutes=5)
    return finish_night(night)


def test_a_recovery_that_is_never_warm_again_counts_as_a_bound():
    # heating from 05:00 at 0.25 K/h, not warm again when the watch ends: dropping the night
    # would make the house look faster than it is
    record = _slow(8.0, 0.25)
    assert record["comfort_at"] is None
    assert record["heat_up_rate_bound"] is True
    assert record["heat_up_rate"] == pytest.approx(0.25, abs=0.001)
    # no rise at all says nothing about how fast it can (and a rate near zero would stop every
    # setback, and so every new measurement)
    assert _run(2.0, 8.0, None)["heat_up_rate"] is None
    # heating started too late to be watched an hour: no rate (0.92 K in 0.92 h)
    assert _slow(10.0, 1.0)["heat_up_rate"] is None


def test_a_small_rise_still_gives_a_rate():
    # 21.3 -> 21.7 °C (warm again within the margin of 22 °C) in an hour: 0.4 K/h
    night = new_night(START, END, 22.0, 22.0, None)
    now = START
    while now < END + timedelta(hours=1):
        hours = (now - START).total_seconds() / 3600
        observe_night(night, now, 21.7 if hours >= 9 else 21.3, 22.0 if hours >= 8 else 20.0, 30.0, 2.0, False, MARGIN)
        now += timedelta(minutes=5)
    assert finish_night(night)["heat_up_rate"] == pytest.approx(0.4)


def test_no_implausibly_fast_heat_up_rate():
    # warm again within minutes (a cold room's sensor dropping out of the mean): 2 K over at
    # least half an hour is still too fast, none
    assert _run(2.0, 8.0, 8.1)["heat_up_rate"] is None
    # 0.5 K in a quarter of an hour counts as half an hour: slower than it was, so a fast house
    # still learns its rate under the 1 K cap
    assert _run(0.5, 8.0, 8.25)["heat_up_rate"] == 1.0
    assert _run(0.5, 8.0, 8.5)["heat_up_rate"] == 1.0
    # 4 K/h is not a whole house: none rather than a cap that would start heating too late
    assert _run(2.0, 8.0, 8.5)["heat_up_rate"] is None
    assert _run(2.0, 8.0, 8.75)["heat_up_rate"] == pytest.approx(2.667, abs=0.001)


def test_no_heat_up_rate_from_a_small_rise_a_window_or_an_invalid_night():
    # warm again (within the margin of 22 °C) after a rise of only 0.2 K: too little to measure
    night = new_night(START, END, 22.0, 22.0, None)
    now = START
    while now < END + timedelta(hours=1):
        hours = (now - START).total_seconds() / 3600
        observe_night(night, now, 21.8 if hours >= 9 else 21.6, 22.0 if hours >= 8 else 20.0, 30.0, 2.0, False, MARGIN)
        now += timedelta(minutes=5)
    record = finish_night(night)
    assert record["recovery_start"] is not None
    assert record["heat_up_rate"] is None
    # a window before the house is warm again
    assert _run(2.0, 8.0, 11.0, window_at=10.5)["heat_up_rate"] is None
    assert _run(2.0, 8.0, 9.0, gap=(2.0, 5.0))["heat_up_rate"] is None


def test_recovery_starts_when_most_rooms_went_up():
    # eight rooms at 21 °C; at 05:00 seven of them go up one step (the eighth is still cold):
    # the mean rises 0.44 K, less than a step, the median the whole step
    def run(median_given: bool, mean_up: float = 0.5 * 7 / 8):
        night = new_night(START, END, 22.0, 22.0, None)
        now = START
        while now < END + timedelta(hours=1):
            hours = (now - START).total_seconds() / 3600
            up = hours >= 8
            mean = 21.0 + (mean_up if up else 0.0)
            median = 21.5 if up else 21.0
            observe_night(night, now, 21.0, mean, 30.0, 2.0, False, MARGIN, median if median_given else None)
            now += timedelta(minutes=5)
        return night

    assert run(True)["recovery_start"] == (START + timedelta(hours=8)).isoformat()
    assert run(False)["recovery_start"] is None
    # the median alone is not enough (the middle room changed by hand, a room left the mean)
    assert run(True, mean_up=0.2)["recovery_start"] is None


def test_a_night_stored_by_an_earlier_version_is_still_observed():
    night = new_night(START, END, 22.0, 22.0, "test", None)
    for key in ("setpoint_median_min", "indoor_recovery", "indoor_comfort", "indoor_last", "last_at"):
        del night[key]
    now = START
    while now < END + timedelta(hours=1):
        hours = (now - START).total_seconds() / 3600
        observe_night(night, now, 22.0 if hours >= 9 else 20.0, 22.0 if hours >= 8 else 20.0, 30.0, 2.0, False, MARGIN, 21.0)
        now += timedelta(minutes=5)
    record = finish_night(night)
    assert record["recovery_start"] == (START + timedelta(hours=8)).isoformat()
    assert record["heat_up_rate"] == 2.0


def _rated(rate, valid=True, days_ago=1):
    return {"depth": 1.0, "valid": valid, "heat_up_rate": rate, "end": (END - timedelta(days=days_ago)).isoformat()}


def learnt_heat_up_rate(nights, now):
    """The learnt rate of nights without a dead time (the whole recoveries' rate)."""
    heat_up = learnt_heat_up(nights, now)
    return heat_up.rate if heat_up is not None else None


def test_learnt_heat_up_rate_from_the_last_nights():
    assert learnt_heat_up_rate([_rated(1.0), _rated(1.0)], END) is None
    # nights without a rate (no setback, older records) and invalid nights do not count
    nights = [_rated(1.0), {"depth": 0.0, "valid": True}, _rated(5.0, valid=False), _rated(0.8)]
    assert learnt_heat_up_rate(nights, END) is None
    nights.append(_rated(0.6))
    # lower quartile of 1.0, 0.8 and 0.6
    assert learnt_heat_up_rate(nights, END) == pytest.approx(0.7)
    # only the last five: the fast nights before a gradual heat-up drop out
    nights = [_rated(3.0)] * 10 + [_rated(r) for r in (0.5, 0.6, 0.7, 0.8, 0.9)]
    assert learnt_heat_up_rate(nights, END) == pytest.approx(0.6)


def test_learnt_heat_up_rate_ages_out():
    # rates older than 30 days do not count: back to unlearnt (1 K/h, 1 K cap), so a rate
    # too slow to allow a setback cannot keep the house from ever measuring again
    nights = [_rated(0.1, days_ago=40), _rated(0.1, days_ago=35), _rated(0.1, days_ago=31)]
    assert learnt_heat_up_rate(nights, END) is None
    assert learnt_heat_up_rate(nights, END - timedelta(days=10)) == pytest.approx(0.1)
    # a record from another version without an end, or a broken one, does not count
    assert learnt_heat_up_rate([{"valid": True, "heat_up_rate": 1.0}] * 3, END) is None
    broken = [{"valid": True, "heat_up_rate": 1.0, "end": end} for end in ("x", 5, "2026-01-10T07:00:00")]
    assert learnt_heat_up_rate(broken, END) is None
    # an end in another offset is the same moment
    other = (END - timedelta(days=1)).astimezone(ZoneInfo("America/New_York")).isoformat()
    assert learnt_heat_up_rate([{"valid": True, "heat_up_rate": 1.0, "end": other}] * 3, END) == 1.0


def test_rates_stored_by_an_earlier_version_outside_the_rules_are_skipped():
    # clamped to 10 K/h, or a bound without any rise at the floor
    fast = [_rated(8.0)] * 3
    assert learnt_heat_up_rate(fast, END) is None
    floor = [{**_rated(0.05), "heat_up_rate_bound": True}] * 3
    assert learnt_heat_up_rate(floor, END) is None
    assert learnt_heat_up_rate([_rated(0.05)] * 3, END) == 0.05


def test_recent_window_across_dst_change():
    from datetime import time

    # the night of the spring change: still 21:00 to 07:00 on the wall clock, an hour shorter
    from datetime import UTC

    now = datetime(2026, 3, 29, 3, 30, tzinfo=TZ)
    window = recent_window(now, time(21), time(7), timedelta(hours=3))
    assert window is not None
    start, end = window
    assert (start.hour, end.hour) == (21, 7)
    assert end.astimezone(UTC) - start.astimezone(UTC) == timedelta(hours=9)


def _house_night(
    open_rooms: dict[str, float],
    *,
    comfort_hour: float = 9.0,
    rooms: tuple[str, ...] = ("a", "b", "c"),
    setbacks: dict[str, float] | None = None,
    lag: bool = False,
    late: tuple[str, ...] = (),
    gone: dict[str, list[tuple[float, float]]] | None = None,
) -> dict:
    """Rooms at 21, 22 and 23 °C, set back 2 K (or setbacks) and cooling that much over 5 hours, heating
    from 8 h and warm at 9 h; a room with its window open from the given hour falls 3 K more and its
    thermostat goes to 5 °C. lag: the contact is on 3 minutes before it counts as open; late: rooms
    without values for the first half hour; gone: hours in which a room's sensors have no value."""
    from custom_components.degree_dealer.learning import HouseLearner

    learner = HouseLearner(comfort=22.0)
    starts = dict(zip(rooms, (21.0, 22.0, 23.0, 20.0)))
    now = START
    while now < END + timedelta(hours=1):
        hours = (now - START).total_seconds() / 3600
        samples = {}
        for area in rooms:
            opened = area in open_rooms and hours >= open_rooms[area]
            contact = area in open_rooms and hours >= open_rooms[area] - (0.05 if lag else 0.0)
            recovered = hours >= 8.0
            setback = (setbacks or {}).get(area, 2.0)
            temperature = starts[area] if hours >= comfort_hour else starts[area] - setback * min(hours / 5, 1.0)
            setpoint = 22.0 if recovered else 22.0 - setback
            if contact:
                temperature, setpoint = temperature - 3.0, 5.0
            if area in late and hours < 0.5:
                temperature, setpoint = None, None
            if any(begin <= hours < until for begin, until in (gone or {}).get(area, [])):
                temperature, setpoint = None, None
            samples[area] = (temperature, setpoint, opened, contact)
        temperatures = [sample[0] for sample in samples.values() if sample[0] is not None]
        setpoints = [sample[1] for sample in samples.values() if sample[1] is not None]
        learner.observe_night(
            now,
            (START, END),
            sum(temperatures) / len(temperatures),
            sum(setpoints) / len(setpoints),
            35.0 if hours >= 8.0 else 30.0,
            0.0,
            any(sample[2] for sample in samples.values()),
            MARGIN,
            sorted(setpoints)[len(setpoints) // 2],
            samples,
        )
        now += timedelta(minutes=5)
    learner.observe_night(now, None, None, None, None, None, False, MARGIN)
    return learner.nights[-1]


def test_a_window_leaves_only_its_room_out_of_the_night() -> None:
    closed = _house_night({})
    assert (closed["valid"], closed["depth"], closed["drop"], closed["rooms_left_out"]) == (True, 2.0, 2.0, 0)
    # the bathroom's window opens at 3 h: its outdoor air and shut thermostat are not the house's
    record = _house_night({"b": 3.0})
    assert (record["valid"], record["reason"], record["rooms_left_out"]) == (True, None, 1)
    # the setback the other rooms had, how far they cooled and when they were warm again (the room
    # leaves with its reading of the sample before: 0.01 K)
    assert record["depth"] == 2.0
    assert (record["drop"], record["lowest"]) == (pytest.approx(2.0, abs=0.02), pytest.approx(20.0, abs=0.02))
    assert record["comfort_at"] == closed["comfort_at"]
    # the valves open for the window: the return rise is not the recovery's
    assert closed["return_rise"] is not None and record["return_rise"] is None


def test_too_many_rooms_with_a_window_void_the_night() -> None:
    assert _house_night({"a": 3.0, "b": 4.0})["reason"] == "window"
    # one of two rooms: the other is still the house
    assert _house_night({"a": 3.0}, rooms=("a", "b"))["valid"] is True


def test_a_window_after_the_house_is_warm_leaves_no_room_out() -> None:
    record = _house_night({"b": 9.5})
    assert (record["valid"], record["rooms_left_out"]) == (True, 0)


def test_a_night_started_by_the_previous_version_still_counts_any_window() -> None:
    night = new_night(START, END, 22.0, 22.0, "test")
    observe_night(night, START + timedelta(hours=3), 21.0, 20.0, 30.0, 0.0, True, MARGIN)
    assert finish_night(night)["reason"] == "window"


def test_a_window_opened_while_the_house_heats_up_voids_the_night() -> None:
    # the room left out would hide that it is still cold from the comfort verdict
    assert _house_night({"b": 8.5})["reason"] == "window"


def test_leaving_a_room_out_does_not_move_the_house() -> None:
    planned = (START + timedelta(hours=8)).isoformat()
    # the bedroom not set back: the house mean setback is 1.3 K, and leaving a set back room out
    # must not look like heating starting
    record = _house_night({"a": 3.0}, setbacks={"c": 0.0})
    assert (record["valid"], record["depth"], record["recovery_start"]) == (True, 1.3, planned)
    # a thermostat that shuts the moment the contact opens, 3 minutes before it counts as open:
    # the room keeps its last reading meanwhile, so neither the depth nor the recovery move
    record = _house_night({"b": 3.0}, lag=True)
    assert (record["valid"], record["depth"], record["recovery_start"]) == (True, 2.0, planned)
    assert record["drop"] == pytest.approx(2.0, abs=0.02)


def test_a_room_without_values_at_the_start_joins_from_its_first() -> None:
    record = _house_night({}, late=("c",))
    assert (record["valid"], record["depth"], record["recovery_start"]) == (True, 2.0, (START + timedelta(hours=8)).isoformat())
    assert record["drop"] == pytest.approx(2.0, abs=0.02)


def test_a_sensor_gone_keeps_its_room_at_its_last_reading() -> None:
    closed = _house_night({})
    keys = ("valid", "depth", "drop", "lowest", "recovery_start", "comfort_at", "rooms_left_out")
    # the coldest room's sensor is gone while the house cools, then while it heats up, then on and
    # off all night: once it is back the night is the same as without the gap
    for gone in ([(1.0, 4.0)], [(8.0, 8.5)], [(hour / 4, hour / 4 + 0.1) for hour in range(2, 36, 2)]):
        record = _house_night({}, gone={"a": gone})
        assert {key: record[key] for key in keys} == {key: closed[key] for key in keys}
        assert record["drop"] == closed["drop"]


def test_a_sensor_back_after_a_gap_is_not_rebased_away() -> None:
    night = new_night(START, END, 20.0, 20.0, "test")
    rooms = {"a": (20.0, 20.0, False, False), "b": (20.0, 20.0, False, False), "c": (20.0, 20.0, False, False)}
    start_rooms(night, rooms)
    now = START + timedelta(hours=7)
    assert house_sample(night, now, rooms)[0] == pytest.approx(20.0)
    # c's sensor is gone for a sample while the others heat up: it counts with its last reading
    gap = {"a": (22.0, 22.0, False, False), "b": (22.0, 22.0, False, False), "c": (None, None, False, False)}
    assert house_sample(night, now + timedelta(minutes=5), gap)[0] == pytest.approx(64.0 / 3)
    # back at 20.5 K: the house is the true mean (the previous version kept 22.0 for the rest of the night)
    back = {"a": (22.0, 22.0, False, False), "b": (22.0, 22.0, False, False), "c": (20.5, 22.0, False, False)}
    assert house_sample(night, now + timedelta(minutes=10), back)[0] == pytest.approx(21.5)
    # a room missing from the samples altogether also keeps its last reading
    missing = {"a": (22.0, 22.0, False, False), "b": (22.0, 22.0, False, False)}
    assert house_sample(night, now + timedelta(minutes=15), missing)[:2] == (pytest.approx(21.5), pytest.approx(22.0))


def test_the_rooms_of_a_night_survive_storage() -> None:
    import json

    night = new_night(START, END, 22.0, 22.0, "test")
    rooms = {"a": (21.0, 20.0, False, False), "b": (23.0, 20.0, False, False)}
    start_rooms(night, rooms)
    house_sample(night, START + timedelta(hours=1), rooms)
    # a sample of three values (a version without the contact state) counts the window as the contact
    windowed = {"a": (20.0, 20.0, False), "b": (21.0, 5.0, True)}
    first = house_sample(night, START + timedelta(hours=2), windowed)
    assert night["opened"] == ["b"]
    stored = json.loads(json.dumps(night))
    later = {"a": (19.5, 20.0, False), "b": (20.0, 5.0, True)}
    assert house_sample(stored, START + timedelta(hours=3), later) == house_sample(night, START + timedelta(hours=3), later)
    # b leaves with its reading of the sample before (23 °C), a has cooled 1 K: half of that
    assert first[0] == pytest.approx(21.5)
    assert stored == night


def test_the_morning_setpoint_counts_the_thermostats_that_answer_from_where_they_started() -> None:
    night = new_night(START, END, 20.0, 20.0, "test")
    # c has no setpoint at the start: it starts from its first one, a night value
    start_rooms(night, {"a": (20.0, 22.0, False, False), "b": (20.0, 18.0, False, False), "c": (20.0, None, False, False)})
    assert night["setpoint_start"] == 20.0
    house_sample(night, START + timedelta(minutes=30), {"a": (20.0, 22.0, False, False), "b": (20.0, 18.0, False, False), "c": (20.0, None, False, False)})
    house_sample(night, START + timedelta(hours=1), {"a": (19.0, 20.0, False, False), "b": (19.0, 16.0, False, False), "c": (19.0, 20.0, False, False)})
    # a back where it started, b behind a contact just on (its thermostat's window mode): b keeps
    # its night reading in the night's setpoint and does not count here
    contact = {"a": (20.0, 22.0, False, False), "b": (20.0, 10.0, False, True), "c": (20.0, None, False, False)}
    assert house_sample(night, START + timedelta(hours=9), contact)[5] == pytest.approx(20.0)
    # both back where they started, c gone with its night value: the house went back to 20 °C (the
    # night's own setpoint keeps its rebasing for c, the setpoint of those that answer does not)
    morning = {"a": (20.0, 22.0, False, False), "b": (20.0, 18.0, False, False), "c": (20.0, None, False, False)}
    assert house_sample(night, START + timedelta(hours=9, minutes=5), morning)[1] < 20.0
    assert house_sample(night, START + timedelta(hours=9, minutes=5), morning)[5] == pytest.approx(20.0)
    # c back at 22 °C: where it started is a night value, so it does not count as 2 K above it
    morning["c"] = (20.0, 22.0, False, False)
    assert house_sample(night, START + timedelta(hours=9, minutes=10), morning)[5] == pytest.approx(20.0)
    # none answers: no such setpoint
    assert house_sample(night, START + timedelta(hours=9, minutes=10), {})[5] is None


@pytest.mark.parametrize("stored_by_earlier_version", [False, True])
def test_a_thermostat_that_answers_before_the_setback_counts_in_the_morning(stored_by_earlier_version: bool) -> None:
    night = new_night(START, END, 20.0, 20.0, "test")
    start_rooms(night, {"a": (20.0, 22.0, False, False), "b": (20.0, 18.0, False, False), "c": (20.0, None, False, False)})
    if stored_by_earlier_version:
        del night["setpoint_lowered"]
    # c answers with its day setpoint before any thermostat went down: where the house goes back to
    house_sample(night, START + timedelta(minutes=30), {"a": (20.0, 22.0, False, False), "b": (20.0, 18.0, False, False), "c": (20.0, 22.0, False, False)})
    house_sample(night, START + timedelta(hours=1), {"a": (19.0, 20.0, False, False), "b": (19.0, 16.0, False, False), "c": (19.0, 20.0, False, False)})
    # b and c back, a not yet: c counts with them (an earlier version's night does not know whether
    # c started before the setback, so it is left out as before)
    morning = {"a": (20.0, 20.0, False, False), "b": (20.0, 18.0, False, False), "c": (20.0, 22.0, False, False)}
    live = house_sample(night, START + timedelta(hours=9), morning)[5]
    assert live == pytest.approx(19.0 if stored_by_earlier_version else 20.0 - 2.0 / 3)
    assert night.get("setpoint_late", []) == (["c"] if stored_by_earlier_version else [])


def test_a_thermostat_that_answers_after_the_setback_began_is_a_late_start() -> None:
    night = new_night(START, END, 20.0, 20.0, "test")
    start_rooms(night, {"a": (20.0, 22.0, False, False), "b": (20.0, 18.0, False, False), "c": (20.0, None, False, False)})
    house_sample(night, START + timedelta(hours=1), {"a": (19.0, 20.0, False, False), "b": (19.0, 18.0, False, False), "c": (19.0, None, False, False)})
    assert night["setpoint_lowered"] is True
    # a is back at its start, b never went down: the setback began all the same
    house_sample(night, START + timedelta(hours=2), {"a": (19.0, 22.0, False, False), "b": (19.0, 18.0, False, False), "c": (19.0, 20.0, False, False)})
    assert night["setpoint_late"] == ["c"]


def test_the_morning_setpoint_is_never_lowered_by_a_thermostat_gone() -> None:
    # d went back higher than the others before it went: the night's own setpoint keeps it, so
    # the target is not lowered by leaving it out
    night = new_night(START, END, 22.0, 22.0, "test", (START + timedelta(hours=8)).isoformat(), True)
    observe_night(night, START, 22.0, 22.0, 30.0, 2.0, False, MARGIN)
    observe_night(night, START + timedelta(hours=1), 20.0, 20.0, 30.0, 2.0, False, MARGIN)
    observe_night(night, START + timedelta(hours=8), 20.0, 21.25, 30.0, 2.0, False, MARGIN, None, None, 21.0)
    assert night["setpoint_morning"] == 21.25
    observe_night(night, START + timedelta(hours=8, minutes=5), 20.0, 21.5, 30.0, 2.0, False, MARGIN, None, None, 22.0)
    assert night["setpoint_morning"] == 22.0
    # with no setpoint of those that answer the night's setpoint counts
    observe_night(night, START + timedelta(hours=8, minutes=10), 20.0, 22.5, 30.0, 2.0, False, MARGIN, None, None, None)
    assert night["setpoint_morning"] == 22.5
