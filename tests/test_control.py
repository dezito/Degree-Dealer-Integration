"""The control's pure logic: targets, heat-up in steps, regulation and what is written."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.degree_dealer.control import (
    FROST,
    MAX_TRIES,
    OFFSET_LIMIT,
    OVERRIDE_CHANGE,
    OVERRIDE_HOURS,
    OVERRIDE_KEEP,
    Decision,
    Night,
    Plan,
    RoomControl,
    ThermostatState,
    changed_by_hand,
    decide,
    hold_boost,
    hold_floor,
    hold_override,
    is_away,
    mark_sent,
    note_reported,
    plan_room,
    regulate,
    set_override,
    set_target,
    step_up,
)
from custom_components.degree_dealer.weekly import Level

NOW = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
NIGHT = Night(NOW, NOW + timedelta(hours=8), 2.0, NOW + timedelta(hours=5))


DAY, OUT = Level(False, 21, 21), Level(True, 18, 21)


def _plan(room: RoomControl, now: datetime = NOW, level=DAY, night=None, away=None, floor=None, min_room=16.0, **more):  # type: ignore[no-untyped-def]
    return plan_room(room, now, level, night, away, "away", floor, min_room, **more)


def test_the_day_follows_the_weekly_plan_with_the_rooms_offset() -> None:
    room = RoomControl(offset=1)
    assert _plan(room).target == 22
    assert (_plan(room, level=OUT).target, _plan(room, level=OUT).reason) == (19, "away_period")
    # kept warmer where mould would grow, but never above the day temperature
    assert _plan(room, level=OUT, floor=20.2).target == 20.2
    assert _plan(room, level=OUT, floor=25).target == 22
    assert _plan(RoomControl(offset=-10), level=Level(False, 8, 8)).target == 5


def test_the_night_sets_back_and_heats_up_again() -> None:
    room = RoomControl(offset=0)
    assert _plan(room, night=NIGHT).target == 19
    later = _plan(room, NOW + timedelta(hours=5), night=NIGHT)
    assert (later.target, later.recovering) == (21, True)
    # not warmer than the morning is meant to be
    assert _plan(room, NOW + timedelta(hours=5), night=NIGHT, morning=Level(True, 20, 21)).target == 20
    # and never below the night's own before it ends
    assert _plan(room, NOW + timedelta(hours=5), night=NIGHT, morning=Level(True, 18, 21)).target == 19
    # from an away period to a warm morning
    assert _plan(room, NOW + timedelta(hours=5), level=OUT, night=NIGHT, morning=DAY).target == 21
    # a night without a fixed setback is no setback
    assert _plan(room, night=Night(NOW, NOW + timedelta(hours=8))).target == 21


def test_the_night_is_never_below_the_plans_night_temperature() -> None:
    night = Night(NOW, NIGHT.end, 4.0, NIGHT.recovery_start, 18.0)
    assert _plan(RoomControl(offset=0), night=night).target == 18
    assert _plan(RoomControl(offset=2), night=night).target == 20
    # lower than the lowest room temperature is not possible
    assert _plan(RoomControl(offset=-4), night=night).target == 16


def test_a_room_already_lowered_is_not_set_back_below_the_lowest_room_temperature() -> None:
    assert _plan(RoomControl(offset=-1), level=OUT, night=NIGHT).target == 16
    assert _plan(RoomControl(offset=-3), level=OUT, night=NIGHT).target == 15


def test_the_night_keeps_the_mould_limit_whatever_the_depth_was_fixed_for() -> None:
    assert _plan(RoomControl(offset=0), night=Night(NOW, NIGHT.end, 4.0, NIGHT.recovery_start), floor=18.5).target == 18.5


def test_leaving_in_the_night_does_not_raise_the_heat() -> None:
    room = RoomControl(offset=0)
    night = Night(NOW, NIGHT.end, 4.0, NIGHT.recovery_start)
    assert _plan(room, night=night, away=18).target == 17
    assert _plan(room, NIGHT.recovery_start, night=night, away=18).target == 18


def test_the_next_temperature_ahead_of_time_and_the_summer() -> None:
    room = RoomControl(offset=0)
    ahead = _plan(room, level=OUT, ahead=(DAY, "preheat"))
    assert (ahead.target, ahead.reason, ahead.key, ahead.recovering) == (21, "preheat", "day", True)
    assert _plan(room, ahead=(OUT, "early_stop")).target == 18
    # nobody home goes before it, a stopped heating before both
    assert _plan(room, level=OUT, ahead=(DAY, "preheat"), away=17).target == 17
    assert (_plan(room, summer=True, away=17).target, _plan(room, summer=True).reason) == (FROST, "summer")


def _override(room: RoomControl, plan: Plan, hours: float, mode: str) -> float | None:
    return hold_override(room, plan, NOW + timedelta(hours=hours), mode, 3)


def test_how_long_a_change_by_hand_holds() -> None:
    day, out, gone = Plan(21, "day", "day"), Plan(18, "away_period", "day:away"), Plan(17, "away", "away")
    for mode, until_change, after in ((OVERRIDE_CHANGE, None, None), (OVERRIDE_HOURS, 23, None), (OVERRIDE_KEEP, 23, 23)):
        room = RoomControl(offset=0)
        set_override(room, NOW, 23, None)
        assert _override(room, day, 0, mode) == 23
        assert _override(room, out, 2, mode) == until_change
        assert _override(room, out, 3.1, mode) == after
    # the longer ones wait while nobody is home, and come back
    room = RoomControl(offset=0)
    set_override(room, NOW, 23, "day")
    assert _override(room, gone, 1, OVERRIDE_KEEP) is None
    assert _override(room, day, 9, OVERRIDE_KEEP) == 23
    # while the heating rests it ends with the plan's day too, or after its hours
    summer, summer_night = _plan(room, summer=True), _plan(room, summer=True, night=NIGHT)
    set_override(room, NOW, 23, summer.key)
    assert _override(room, summer_night, 1, OVERRIDE_HOURS) == 23
    assert _override(room, summer_night, 1, OVERRIDE_CHANGE) is None
    # set while nobody is home: meant for now
    set_override(room, NOW, 22, "away")
    assert _override(room, gone, 1, OVERRIDE_HOURS) == 22


def test_a_boost_ends_by_itself_and_with_a_change_by_hand() -> None:
    room = RoomControl(boost=23, boost_until=(NOW + timedelta(hours=1)).isoformat())
    assert hold_boost(room, NOW) == 23
    assert hold_boost(room, NOW + timedelta(hours=1)) is None and room.boost_until is None
    room = RoomControl(boost=23, boost_until=(NOW + timedelta(hours=1)).isoformat())
    set_override(room, NOW, 20, None)
    assert hold_boost(room, NOW) is None


def test_a_wavering_mould_limit_does_not_move_the_target() -> None:
    room = RoomControl()
    assert [hold_floor(room, value, NOW) for value in (18.2, 18.3, 18.4, 18.5, 18.2, 18.0)] == [18.5] * 6
    assert hold_floor(room, 18.6, NOW) == 19.0
    assert hold_floor(room, 18.1, NOW) == 18.5
    # not known for a while: kept; for long: none
    assert hold_floor(room, None, NOW + timedelta(hours=5)) == 18.5
    assert hold_floor(room, None, NOW + timedelta(hours=7), keep=True) == 18.5  # not during a night
    assert hold_floor(room, None, NOW + timedelta(hours=7)) is None


def test_a_slow_thermostat_and_a_window_closed_again() -> None:
    """7 °C is on its way while the thermostat still shows 21: 21 must be sent again, not taken for granted."""
    thermostat = ThermostatState(sent=21, sent_at=NOW.isoformat(), confirmed=True)
    mark_sent(thermostat, NOW, 7, 0.5, 21)
    now = NOW + timedelta(minutes=5)
    assert decide(thermostat, now, 21, 21, 21, 0.5, True).send
    mark_sent(thermostat, now, 21, 0.5, 21)
    assert decide(thermostat, now + timedelta(minutes=1), 21, 21, 21, 0.5, False) == Decision()
    assert not thermostat.confirmed
    # the late 7 is ours, no change by hand, and is corrected
    assert not changed_by_hand(thermostat, NOW, 7, 0.5)
    assert decide(thermostat, now + timedelta(minutes=10), 21, 21, 7, 0.5, False).send


def test_a_change_by_hand_before_the_next_update_is_seen() -> None:
    thermostat = ThermostatState(sent=21, sent_at=NOW.isoformat(), confirmed=True)
    mark_sent(thermostat, NOW, 19, 0.5, 21)
    assert not changed_by_hand(thermostat, NOW, 21, 0.5)  # not taken yet
    assert changed_by_hand(thermostat, NOW, 22, 0.5)
    note_reported(thermostat, NOW, 19, 0.5)
    assert not changed_by_hand(thermostat, NOW, 21, 0.5)  # an optimistic integration polls the old value
    assert changed_by_hand(thermostat, NOW + timedelta(minutes=3), 21, 0.5)  # taken, and turned back


def test_a_thermostat_with_whole_degrees_is_no_change_by_hand() -> None:
    thermostat = ThermostatState(sent=19, sent_at=NOW.isoformat(), confirmed=True)
    mark_sent(thermostat, NOW, 19.5, 0.5, 19)
    note_reported(thermostat, NOW, 20, 0.5)
    assert thermostat.confirmed and not changed_by_hand(thermostat, NOW + timedelta(hours=1), 20, 0.5)
    # and rounded back to what it showed: accepted, not reported as a fault
    mark_sent(thermostat, NOW, 20.2, 0.1, 20)
    assert not decide(thermostat, NOW + timedelta(minutes=10), 20.2, 20.2, 20, 0.1, False).send
    assert thermostat.confirmed


def test_a_deaf_thermostat_is_never_read_as_changed_by_hand() -> None:
    thermostat = ThermostatState(sent=17, sent_at=NOW.isoformat(), confirmed=True)
    for index in range(10):
        mark_sent(thermostat, NOW, 18 + index / 2, 0.5, 17)
    assert not changed_by_hand(thermostat, NOW, 17, 0.5)


def test_fine_steps_are_not_written_for_every_tenth_and_rounding_is_no_change_by_hand() -> None:
    thermostat = ThermostatState(sent=21, sent_at=NOW.isoformat(), confirmed=True)
    later = NOW + timedelta(minutes=30)
    assert not decide(thermostat, later, 21.2, 21.2, 21, 0.1, False).send
    assert decide(thermostat, later, 21.3, 21.3, 21, 0.1, False).send
    mark_sent(thermostat, later, 21.3, 0.1, 21)
    note_reported(thermostat, later, 21.5, 0.1)
    assert thermostat.confirmed and thermostat.sent == 21.5


def test_away_wins_and_never_heats_more_than_home() -> None:
    room = RoomControl(offset=0)
    assert _plan(room, away=17).target == 17
    assert _plan(room, away=17, floor=18.5).target == 18.5
    assert _plan(room, level=Level(True, 16, 21), away=17).target == 16
    assert _plan(RoomControl(offset=0, enabled=False), away=17).target == FROST


def test_heating_up_in_steps_follows_the_room() -> None:
    room = RoomControl(offset=0, target=19)
    _plan(room)
    now = NIGHT.recovery_start
    assert now is not None
    plan = _plan(room, now, night=NIGHT)
    assert step_up(room, plan, now, 19.1, steps=True) == 19.5
    assert step_up(room, plan, now + timedelta(minutes=5), 19.1, steps=True) == 19.5
    assert step_up(room, plan, now + timedelta(minutes=10), 19.3, steps=True) == 20.0
    # a room that does not follow still gets its next step
    assert step_up(room, plan, now + timedelta(minutes=41), 19.3, steps=True) == 20.5
    # the night's end gives the full target, whatever step it was at
    assert step_up(room, _plan(room, NIGHT.end), NIGHT.end, 19.3, steps=True) == 21
    assert room.step is None
    assert step_up(RoomControl(offset=0, target=19), plan, now, 19.1, steps=False) == 21


def test_a_room_that_did_not_cool_starts_its_steps_where_it_is() -> None:
    room = RoomControl(offset=0, target=18)
    plan = _plan(room, NOW + timedelta(hours=5), night=NIGHT)
    assert step_up(room, plan, NOW, 20.2, steps=True) == 20.5


def _settled(error: float, hours: float, demand: float | None = 40.0, paused: bool = False, stood: float = 5.0) -> tuple[RoomControl, float]:
    room = RoomControl(comfort=21)
    set_target(room, 21, NOW - timedelta(hours=stood))
    offset = 0.0
    for tick in range(int(hours * 12) + 1):
        offset = regulate(room, NOW + timedelta(minutes=5 * tick), 21 - error, demand, paused)
    return room, offset


def test_the_regulation_learns_the_offset_slowly_and_within_its_limit() -> None:
    room, offset = _settled(0.5, 2)
    assert room.integral == pytest.approx(0.4, abs=0.01)
    assert offset == pytest.approx(0.8, abs=0.01)
    room, offset = _settled(1.0, 48)
    assert (room.integral, offset) == (OFFSET_LIMIT, OFFSET_LIMIT)
    room, _ = _settled(-1.0, 48)
    assert room.integral == -OFFSET_LIMIT


@pytest.mark.parametrize(
    ("error", "demand", "paused", "stood"),
    [
        (0.5, 100, False, 5),  # the valve is fully open: a higher setpoint does nothing
        (-0.5, 0, False, 5),  # shut: the sun
        (0.5, 40, True, 5),  # a window
        (3.0, 40, False, 5),  # heating up
        (0.05, 40, False, 5),  # there
    ],
)
def test_what_teaches_the_regulation_nothing(error: float, demand: float, paused: bool, stood: float) -> None:
    room, _ = _settled(error, 3, demand, paused, stood)
    assert room.integral == 0


def test_the_regulation_waits_after_a_new_target_and_without_a_sensor() -> None:
    room = RoomControl(comfort=21, integral=1.0)
    set_target(room, 21, NOW)
    assert regulate(room, NOW + timedelta(minutes=5), 20.5, 40, False) == 1.0
    set_target(room, 21, NOW - timedelta(hours=5))
    assert regulate(room, NOW + timedelta(minutes=10), None, 40, False) == 1.0


def test_a_gap_counts_as_at_most_a_quarter_of_an_hour() -> None:
    room = RoomControl(comfort=21)
    set_target(room, 21, NOW - timedelta(hours=5))
    regulate(room, NOW, 20, 40, False)
    regulate(room, NOW + timedelta(hours=10), 20, 40, False)
    assert room.integral == pytest.approx(0.1)


def test_writing_confirming_and_a_change_by_hand() -> None:
    thermostat = ThermostatState()
    assert decide(thermostat, NOW, 21, 21, 19, 0.5, True).send
    mark_sent(thermostat, NOW, 21, 0.5)
    # not shown yet: not a change by hand, and not sent again at once
    late = decide(thermostat, NOW + timedelta(minutes=5), 21, 21, 19, 0.5, False)
    assert not late.send and not late.manual
    assert decide(thermostat, NOW + timedelta(minutes=10), 21, 21, 19, 0.5, False).send
    assert not decide(thermostat, NOW + timedelta(minutes=12), 21, 21, 21, 0.5, False).send
    assert thermostat.confirmed
    assert decide(thermostat, NOW + timedelta(minutes=20), 21, 21, 23, 0.5, False).manual


def test_the_regulation_writes_seldom() -> None:
    thermostat = ThermostatState(sent=21, sent_at=NOW.isoformat(), confirmed=True)
    assert not decide(thermostat, NOW + timedelta(minutes=5), 21.5, 21.5, 21, 0.5, False).send
    # past the rounding only: it would go back and forth
    assert not decide(thermostat, NOW + timedelta(minutes=30), 21.5, 21.3, 21, 0.5, False).send
    assert decide(thermostat, NOW + timedelta(minutes=30), 21.5, 21.4, 21, 0.5, False).send
    assert decide(thermostat, NOW + timedelta(minutes=5), 21.5, 21.3, 21, 0.5, True).send


def test_a_thermostat_that_takes_nothing_is_reported_and_left_in_peace() -> None:
    thermostat = ThermostatState()
    now = NOW
    for _ in range(MAX_TRIES):
        assert decide(thermostat, now, 21, 21, 19, 0.5, False).send
        mark_sent(thermostat, now, 21, 0.5)
        now += timedelta(minutes=10)
    assert thermostat.rejecting
    assert not decide(thermostat, now, 21, 21, 19, 0.5, False).send
    assert decide(thermostat, now + timedelta(hours=1), 21, 21, 19, 0.5, False).send
    decide(thermostat, now + timedelta(hours=1), 21, 21, 21, 0.5, False)
    assert not thermostat.rejecting


@pytest.mark.parametrize(
    ("entity_id", "state", "away"),
    [
        ("zone.home", "0", True),
        ("zone.home", "2", False),
        ("person.a", "home", False),
        ("person.a", "Work", True),
        ("group.family", "not_home", True),
        ("group.family", "home", False),
        ("input_boolean.home", "off", True),
        ("binary_sensor.home", "on", False),
        ("person.a", "unknown", None),
        ("zone.home", "unavailable", None),
    ],
)
def test_presence(entity_id: str, state: str, away: bool | None) -> None:
    assert is_away(entity_id, state) is away


def test_stored_state_survives_and_ignores_other_versions() -> None:
    room = RoomControl(comfort=21, thermostats={"climate.a": ThermostatState(sent=21, confirmed=True)})
    assert RoomControl.from_dict(room.to_dict()) == room
    assert RoomControl.from_dict({"comfort": 20, "later": 1, "thermostats": {"climate.a": {"sent": 20, "new": 2}}}).thermostats["climate.a"].sent == 20
    assert RoomControl.from_dict(None) == RoomControl()


def _hours(thermostat: ThermostatState, start, wanted: float, shows, hours: float, target_new: bool = False) -> int:
    """How often it is written to in the hours after a new target. shows: what it makes of a setpoint."""
    writes = 0
    reported = shows(thermostat.sent)
    for step in range(int(hours * 12)):
        now = start + step * timedelta(minutes=5)
        if decide(thermostat, now, wanted, wanted, reported, 0.5, step == 0).send:
            mark_sent(thermostat, now, wanted, 0.5, reported)
            writes += 1
            reported = shows(wanted)
            note_reported(thermostat, now, reported, 0.5)
    return writes


@pytest.mark.parametrize(("shows", "most"), [(lambda value: float(int(value + 0.5)), 1), (lambda value: float(int(value)), 2)])
def test_whole_degrees_are_not_written_again_and_again(shows, most) -> None:
    thermostat = ThermostatState(sent=19, sent_at=NOW.isoformat(), confirmed=True)
    assert _hours(thermostat, NOW + timedelta(hours=1), 19.5, shows, 6) <= most
    assert thermostat.confirmed and not thermostat.rejecting
    # and the next real change goes out at once
    assert decide(thermostat, NOW + timedelta(hours=8), 21, 21, thermostat.sent, 0.5, True).send


def test_the_regulation_waits_after_an_open_window() -> None:
    room = RoomControl(target=21, target_since=(NOW - timedelta(hours=9)).isoformat())
    regulate(room, NOW, 19.8, 50, True)
    assert regulate(room, NOW + timedelta(minutes=30), 20.0, 50, False) == 0
    assert regulate(room, NOW + timedelta(minutes=70), 20.0, 50, False) > 0


def test_tenths_said_but_whole_degrees_held_settles() -> None:
    thermostat = ThermostatState(sent=20, sent_at=NOW.isoformat(), confirmed=True)
    writes, now = 0, NOW + timedelta(hours=1)
    for _ in range(72):
        now += timedelta(minutes=5)
        if decide(thermostat, now, 19.6, 19.6, 20, 0.1, False).send:
            mark_sent(thermostat, now, 19.6, 0.1, 20)
            writes += 1
    assert writes == 2 and thermostat.confirmed and not thermostat.rejecting


def test_stored_hand_backs_of_another_version() -> None:
    from custom_components.degree_dealer.control import HandBack

    assert HandBack.from_dict({"temperature": 21, "since": NOW.isoformat(), "new_field": 1}) is not None
    assert HandBack.from_dict({"temperature": 21}) is None
    assert HandBack.from_dict("broken") is None
