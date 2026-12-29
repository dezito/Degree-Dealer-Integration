"""The house's plan for the next 3 days (outlook.py), by the control's own rules."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from custom_components.degree_dealer.const import default_options
from custom_components.degree_dealer.control import FROST
from custom_components.degree_dealer.outlook import HOURS, HouseMode, PlannedNight, outlook as _outlook
from custom_components.degree_dealer.weekly import house_plan

CPH = ZoneInfo("Europe/Copenhagen")


def outlook(*args, **kwargs):  # type: ignore[no-untyped-def]
    """The rules over the first 24 hours; the 3 days shown are test_three_days."""
    kwargs.setdefault("hours", 24)
    return _outlook(*args, **kwargs)


def _local(*args: int) -> datetime:
    return datetime(*args, tzinfo=CPH)


def _plan(**options):  # type: ignore[no-untyped-def]
    # day 21 °C, night 18 °C and away 18 °C, nights from 22:00 to 06:00
    return house_plan({**default_options(), **options})


def _rows(rows):  # type: ignore[no-untyped-def]
    return [(row["start"].astimezone(CPH).strftime("%a %H:%M"), row["temperature"], row["reason"]) for row in rows]


MONDAY_AWAY = {"away_periods": {"monday": [["08:00", "15:00"]]}}


def test_the_day_the_night_and_the_heat_up_after_it() -> None:
    now = _local(2027, 1, 4, 12, 0)  # a Monday
    night = PlannedNight(_local(2027, 1, 4, 22, 0), _local(2027, 1, 5, 6, 0), 2.0, _local(2027, 1, 5, 4, 30), True)
    rows = outlook(now, _plan(**MONDAY_AWAY), {}, night, 16.0)
    assert _rows(rows) == [
        ("Mon 12:00", 18.0, "away_period"),
        ("Mon 15:00", 21.0, "day"),
        ("Mon 22:00", 19.0, "night"),  # 2 K below the evening's 21 °C, above the night temperature of 18 °C
        ("Tue 04:30", 21.0, "recovery"),
        ("Tue 06:00", 21.0, "day"),
    ]
    assert rows[0]["start"] == now.astimezone(UTC) and rows[-1]["end"] == now.astimezone(UTC) + timedelta(hours=24)
    assert all(row["fixed"] for row in rows)
    assert all(before["end"] == after["start"] for before, after in zip(rows, rows[1:]))


def test_the_night_is_never_below_the_lowest_room_temperature_and_the_night_temperature() -> None:
    now = _local(2027, 1, 4, 21, 0)
    night = PlannedNight(_local(2027, 1, 4, 22, 0), _local(2027, 1, 5, 6, 0), 6.0, _local(2027, 1, 5, 3, 0), True)
    assert _rows(outlook(now, _plan(), {}, night, 16.0))[1] == ("Mon 22:00", 18.0, "night")
    assert _rows(outlook(now, _plan(night_temperature=15.0), {}, night, 16.5))[1] == ("Mon 22:00", 16.5, "night")


def test_a_preview_and_a_night_without_a_plan() -> None:
    now = _local(2027, 1, 4, 12, 0)
    preview = PlannedNight(_local(2027, 1, 4, 22, 0), _local(2027, 1, 5, 6, 0), 1.0, _local(2027, 1, 5, 5, 0), False)
    rows = outlook(now, _plan(), {}, preview, 16.0)
    assert [(row["reason"], row["fixed"]) for row in rows] == [("day", True), ("night", False), ("recovery", False), ("day", True)]
    # no plan for tonight yet: no setback in it, and said so
    assert _rows(outlook(now, _plan(), {}, None, 16.0))[1] == ("Mon 22:00", 21.0, "night_unplanned")
    # in a night running without a plan the control does not set back either
    assert _rows(outlook(_local(2027, 1, 4, 23, 0), _plan(), {}, None, 16.0))[0] == ("Mon 23:00", 21.0, "night_no_setback")


def test_the_next_night_has_no_plan_yet() -> None:
    now = _local(2027, 1, 4, 23, 0)  # in tonight's night, whose plan is known
    night = PlannedNight(_local(2027, 1, 4, 22, 0), _local(2027, 1, 5, 6, 0), 2.0, _local(2027, 1, 5, 4, 30), True)
    rows = _rows(outlook(now, _plan(), {}, night, 16.0))
    assert rows[0] == ("Mon 23:00", 19.0, "night")
    assert rows[-1] == ("Tue 22:00", 21.0, "night_unplanned")


def test_the_heat_up_before_the_plan_changes() -> None:
    now = _local(2027, 1, 4, 12, 0)
    # 3 K to go at 2 K/h with half an hour before the room warms: from 13:00 on
    rows = outlook(now, _plan(**MONDAY_AWAY), {}, None, 16.0, rate=2.0, lead=0.5, preheat=True)
    assert _rows(rows)[:3] == [("Mon 12:00", 18.0, "away_period"), ("Mon 13:00", 21.0, "preheat"), ("Mon 15:00", 21.0, "day")]
    # switched off, or the rate not learnt: not before the change
    for kwargs in ({"rate": 2.0, "lead": 0.5}, {"rate": None, "preheat": True}):
        assert _rows(outlook(now, _plan(**MONDAY_AWAY), {}, None, 16.0, **kwargs))[1] == ("Mon 15:00", 21.0, "day")


def test_a_holiday_until_the_house_must_warm_up() -> None:
    now = _local(2027, 1, 4, 12, 0)
    mode = HouseMode("holiday", _local(2027, 1, 5, 8, 0), 14.0)
    rows = _rows(outlook(now, _plan(), {}, None, 16.0, mode))
    assert rows[0] == ("Mon 12:00", 14.0, "holiday") and rows[1] == ("Tue 08:00", 21.0, "day")
    # away until it is changed: the day's away temperature, also through the night
    rows = _rows(outlook(now, _plan(), {}, None, 16.0, HouseMode("away")))
    assert {reason for _, _, reason in rows} == {"away"} and {temperature for _, temperature, _ in rows} == {18.0}


def test_the_summer_stop() -> None:
    rows = outlook(_local(2027, 6, 7, 12, 0), _plan(), {}, None, 16.0, summer=True)
    assert [(row["temperature"], row["reason"]) for row in rows] == [(FROST, "summer")]


def test_a_cold_spell_keeps_an_away_period_up() -> None:
    rows = _rows(outlook(_local(2027, 1, 4, 12, 0), _plan(away_temperature=15.0, **MONDAY_AWAY), {}, None, 16.0, cold=1.0))
    assert rows[0] == ("Mon 12:00", 20.0, "cold_snap")


def test_a_day_off_follows_another_weekdays_plan() -> None:
    now = _local(2027, 1, 4, 7, 0)
    assert _rows(outlook(now, _plan(**MONDAY_AWAY), {}, None, 16.0))[1] == ("Mon 08:00", 18.0, "away_period")
    # Monday follows Sunday's plan (no away period)
    assert _rows(outlook(now, _plan(**MONDAY_AWAY), {now.date(): 6}, None, 16.0))[0] == ("Mon 07:00", 21.0, "day")


def test_the_clock_change() -> None:
    """The night of the change to summer time is an hour shorter, and 24 hours are 24 real hours."""
    now = _local(2027, 3, 27, 12, 0)  # Saturday before the change
    rows = outlook(now, _plan(), {}, None, 16.0)
    night = next(row for row in rows if row["reason"] == "night_unplanned")
    assert night["start"].astimezone(CPH).hour == 22 and night["end"].astimezone(CPH).hour == 6
    assert night["end"] - night["start"] == timedelta(hours=7)
    assert rows[-1]["end"].astimezone(CPH) == _local(2027, 3, 28, 13, 0)


def test_the_clock_change_in_the_autumn() -> None:
    """The night of the change back to winter time is an hour longer."""
    rows = outlook(_local(2027, 10, 30, 12, 0), _plan(), {}, None, 16.0)  # Saturday before the change
    night = next(row for row in rows if row["reason"] == "night_unplanned")
    assert night["start"].astimezone(CPH).hour == 22 and night["end"].astimezone(CPH).hour == 6
    assert night["end"] - night["start"] == timedelta(hours=9)
    assert rows[-1]["end"].astimezone(CPH) == _local(2027, 10, 31, 11, 0)


def test_the_rows_start_on_the_minute() -> None:
    rows = outlook(_local(2027, 1, 4, 12, 3, 27), _plan(), {}, None, 16.0)
    assert rows[0]["start"] == _local(2027, 1, 4, 12, 3).astimezone(UTC)


def test_three_days() -> None:
    """The plan shown goes 3 days ahead: the nights after tonight are there without a plan yet."""
    assert HOURS == 72
    now = _local(2027, 1, 4, 12, 0)  # Monday
    night = PlannedNight(_local(2027, 1, 4, 22, 0), _local(2027, 1, 5, 6, 0), 2.0, _local(2027, 1, 5, 4, 30), True)
    rows = _outlook(now, _plan(), {}, night, 16.0)
    assert rows[-1]["end"] == now.astimezone(UTC) + timedelta(hours=72)
    nights = [row for row in rows if row["reason"] in ("night", "night_unplanned")]
    assert [(row["start"].astimezone(CPH).strftime("%a %H:%M"), row["reason"]) for row in nights] == [
        ("Mon 22:00", "night"), ("Tue 22:00", "night_unplanned"), ("Wed 22:00", "night_unplanned")
    ]


def test_the_later_nights_have_their_preview() -> None:
    """A later night with a preview (coordinator._later_nights) is set back, not fixed; one without stays unplanned."""
    now = _local(2027, 1, 4, 12, 0)  # Monday
    night = PlannedNight(_local(2027, 1, 4, 22, 0), _local(2027, 1, 5, 6, 0), 2.0, _local(2027, 1, 5, 4, 30), True)
    tuesday = PlannedNight(_local(2027, 1, 5, 22, 0), _local(2027, 1, 6, 6, 0), 1.0, _local(2027, 1, 6, 5, 0), False)
    rows = _outlook(now, _plan(), {}, night, 16.0, later=(tuesday,))
    nights = [
        (row["start"].astimezone(CPH).strftime("%a %H:%M"), row["temperature"], row["reason"], row["fixed"])
        for row in rows
        if row["reason"] in ("night", "night_unplanned")
    ]
    assert nights == [
        ("Mon 22:00", 19.0, "night", True), ("Tue 22:00", 20.0, "night", False), ("Wed 22:00", 21.0, "night_unplanned", True)
    ]
    # its heat-up starts at its own recovery start
    assert any(row["start"] == _local(2027, 1, 6, 5, 0).astimezone(UTC) and row["fixed"] is False for row in rows)
