"""The house's weekly plan, its nights per weekday, and acting before a change (pure)."""
from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.degree_dealer.const import default_options, night_times
from custom_components.degree_dealer.model import in_window, next_window, night_times_error, recent_window
from custom_components.degree_dealer.weekly import (
    EARLY_STOP,
    PREHEAT,
    act_ahead,
    house_plan,
    level_at,
    next_change,
    night_base,
    parse_week,
    show_week,
)

TZ = ZoneInfo("Europe/Copenhagen")
MONDAY = date(2026, 1, 5)


def _at(day: int, clock: str) -> datetime:
    return datetime.combine(MONDAY + timedelta(days=day), time.fromisoformat(clock), tzinfo=TZ)


def _plan(**options):  # type: ignore[no-untyped-def]
    return house_plan({**default_options(), **options})


WORK = {"away_periods": {"monday": [["08:00", "15:00"], ["18:00", "24:00"]], "tuesday": [["08:00", "15:00"]]}}


def test_a_day_without_its_own_values_has_the_general_ones() -> None:
    plan = _plan(day_temperature=20.5, day_temperature_tuesday=22, night_start="23:00:00", night_start_friday="00:30:00")
    assert plan.day[:2] == (20.5, 22.0)
    assert plan.starts[4] == time(0, 30) and plan.starts[0] == time(23)


def test_the_periods_away() -> None:
    plan = _plan(**WORK, away_temperature_monday=17)
    assert [level_at(plan, _at(0, clock), {}).temperature for clock in ("07:59", "08:00", "15:00", "23:59")] == [21, 17, 21, 17]
    assert level_at(plan, _at(1, "00:00"), {}).away is False
    # an away temperature above the day's does not heat an empty house more
    assert level_at(_plan(**WORK, away_temperature_monday=25), _at(0, "09:00"), {}).temperature == 21


def test_broken_stored_periods_are_no_periods() -> None:
    for broken in (None, [], {"monday": [["15:00", "08:00"]]}, {"monday": [["8"]]}, {"monday": 3}):
        assert level_at(_plan(away_periods=broken), _at(0, "09:00"), {}).away is False


def test_the_next_change() -> None:
    plan = _plan(**WORK)
    change = next_change(plan, _at(0, "09:00"), {})
    assert change is not None and change.at == _at(0, "15:00") and change.level.away is False
    change = next_change(plan, _at(1, "16:00"), {})
    assert change is not None and change.at == _at(7, "08:00")
    assert next_change(_plan(), _at(0, "09:00"), {}) is None
    # midnight with another day temperature is a change too
    change = next_change(_plan(day_temperature_tuesday=22), _at(0, "09:00"), {})
    assert change is not None and (change.at, change.level.temperature) == (_at(1, "00:00"), 22)


def test_a_day_off_follows_another_weekday() -> None:
    plan = _plan(**WORK, day_temperature_sunday=22)
    special = {MONDAY: 6}
    assert level_at(plan, _at(0, "09:00"), special).temperature == 22
    change = next_change(plan, _at(0, "09:00"), special)
    assert change is not None and change.at == _at(1, "00:00")


def test_until_a_night_after_midnight_the_day_before_goes_on() -> None:
    plan = _plan(night_start_friday="01:00:00", day_temperature_friday=22, night_temperature_friday=17, night_temperature_saturday=19)
    assert level_at(plan, _at(5, "00:30"), {}).temperature == 22
    assert level_at(plan, _at(5, "09:00"), {}).temperature == 21
    assert night_base(plan, _at(5, "01:00"), {}) == 17
    assert night_base(plan, _at(5, "22:00"), {}) == 19
    # a day off has the other day's night temperature too
    assert night_base(plan, _at(6, "22:00"), {MONDAY + timedelta(days=6): 5}) == 19


def test_the_nights_of_the_week() -> None:
    starts, ends = night_times({**default_options(), "night_start_friday": "01:00:00", "night_end_saturday": "08:00:00", "night_end_sunday": "09:00:00"})
    # Friday's night starts Saturday at 1 and ends as Saturday's does
    assert next_window(_at(4, "12:00"), starts, ends) == (_at(5, "01:00"), _at(5, "08:00"))
    assert next_window(_at(5, "07:59"), starts, ends) == (_at(5, "01:00"), _at(5, "08:00"))
    assert next_window(_at(5, "08:00"), starts, ends) == (_at(5, "22:00"), _at(6, "09:00"))
    assert not in_window(_at(5, "00:30"), starts, ends) and in_window(_at(3, "23:00"), starts, ends)
    assert recent_window(_at(5, "09:00"), starts, ends, timedelta(hours=2)) == (_at(5, "01:00"), _at(5, "08:00"))
    assert recent_window(_at(5, "10:00"), starts, ends, timedelta(hours=2)) is None


def test_nights_that_cannot_be() -> None:
    week = [time(22)] * 7, [time(6)] * 7
    assert night_times_error(*week) is None
    assert night_times_error([time(22)] * 7, [time(22)] * 7) == "night_empty"
    ends = [time(6)] * 6 + [time(23)]
    assert night_times_error([time(22)] * 7, ends) == "night_overlap"
    # a night of 25 hours, though the next one starts after midnight
    assert night_times_error([time(22)] * 6 + [time(0, 30)], ends) == "night_overlap"
    assert night_times_error([time(1)] * 7, [time(6)] * 7) is None


def test_the_clock_change_does_not_move_a_period() -> None:
    # Sunday 29 March 2026: 2:00 becomes 3:00
    plan = _plan(away_periods={"sunday": [["10:00", "12:00"]]})
    now = datetime(2026, 3, 29, 1, 0, tzinfo=TZ)
    change = next_change(plan, now, {})
    assert change is not None and change.at == datetime(2026, 3, 29, 8, 0, tzinfo=UTC)
    assert (change.at - now).total_seconds() == 8 * 3600


def test_the_action_changes_only_what_it_is_given() -> None:
    options = {**default_options(), **WORK, "day_temperature_monday": 22}
    changed = parse_week(options, {"monday": {"night_end": "05:30", "away_periods": [{"from": "09:00", "to": "00:00"}]}})
    plan = house_plan(changed)
    assert (plan.ends[0], plan.day[0], plan.periods[0], plan.periods[1]) == (time(5, 30), 22, [[540, 1440]], [[480, 900]])
    # what it shows is what it takes
    assert house_plan(parse_week(default_options(), show_week(plan))) == plan


@pytest.mark.parametrize(
    "days",
    [
        {},
        {"funday": {}},
        {"monday": {"day": 21}},
        {"monday": {"day_temperature": 31}},
        {"monday": {"day_temperature": "nan"}},
        {"monday": {"day_temperature": "warm"}},
        {"monday": {"night_start": "24:00"}},
        {"monday": {"night_start": "22:61"}},
        {"monday": {"night_start": 22}},
        {"monday": {"away_periods": [{"from": "10:00", "to": "09:00"}]}},
        {"monday": {"away_periods": [{"from": "08:00", "to": "10:00"}, {"from": "09:00", "to": "11:00"}]}},
        {"monday": {"away_periods": [{"from": "08:00"}]}},
        {"monday": {"away_periods": [{"from": f"{hour:02d}:00", "to": f"{hour:02d}:30"} for hour in range(7)]}},
    ],
)
def test_the_action_refuses_what_is_no_plan(days) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises((TypeError, ValueError)):
        parse_week(default_options(), days)


def _ahead(hours: float, current: float = 18, following: float = 21, **given):  # type: ignore[no-untyped-def]
    values = {
        "temperature": 18.0, "outdoor": 0.0, "rate": 1.0, "lead": 0.5, "time_constant": 60.0, "fast": None, "preheat": True, "early_stop": True,
        **given,
    }
    return act_ahead(hours, current, following, **values)


def test_preheating_starts_in_time_for_the_room() -> None:
    assert _ahead(3.6) is None
    assert _ahead(3.5) == PREHEAT
    assert _ahead(2, temperature=20.9) is None  # warm already
    assert _ahead(2, rate=None) is None and _ahead(2, preheat=False) is None
    assert _ahead(6.1, rate=0.1) is None and _ahead(6, rate=0.1) == PREHEAT


def test_an_early_stop_only_when_the_room_stays_warm() -> None:
    down = {"current": 21, "following": 18, "temperature": 21.0}
    assert _ahead(1, **down) == EARLY_STOP
    assert _ahead(2, **down) is None  # 0.7 K colder by then
    assert _ahead(2, **{**down, "time_constant": 200.0}) == EARLY_STOP
    assert _ahead(2.1, **{**down, "time_constant": 900.0}) is None
    assert _ahead(1, **{**down, "fast": (1.0, 0.5)}) is None
    assert _ahead(1, **{**down, "temperature": 20.5}) is None
    for missing in ("temperature", "outdoor", "time_constant"):
        assert _ahead(1, **{**down, missing: None}) is None
