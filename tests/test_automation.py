"""The summer stop, the way home and the valve exercise (pure)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from custom_components.degree_dealer.automation import Approach, SummerStop, exercise
from custom_components.degree_dealer.control import RoomControl

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


def _follow(stop: SummerStop, start: datetime, hours: float, outdoor: float | None, limit: float = 17) -> bool:
    active = stop.active
    for step in range(int(hours * 4)):
        active = stop.update(start + timedelta(minutes=15 * step), outdoor, limit)
    return active


def test_the_summer_stop_needs_a_day_of_warm_weather() -> None:
    stop = SummerStop()
    assert not _follow(stop, NOW, 23, 25)
    assert _follow(stop, NOW + timedelta(hours=23), 2, 25)
    # a cool night does not start the heating, days of cool weather do
    assert _follow(stop, NOW + timedelta(hours=25), 6, 14)
    assert not _follow(stop, NOW + timedelta(hours=31), 48, 10)


def test_the_summer_stop_has_a_hysteresis() -> None:
    stop = SummerStop(average=17.5, at=NOW.isoformat(), since=(NOW - timedelta(days=3)).isoformat())
    assert stop.update(NOW + timedelta(minutes=5), 17.5, 17)
    assert stop.update(NOW + timedelta(minutes=10), 17.5, 18.4)
    assert not stop.update(NOW + timedelta(minutes=15), 17.5, 18.6)
    assert not stop.update(NOW + timedelta(minutes=20), 17.5, 18)


def test_without_an_outdoor_temperature_the_heating_comes_back() -> None:
    stop = SummerStop(average=25, at=NOW.isoformat(), since=(NOW - timedelta(days=3)).isoformat(), active=True)
    assert stop.update(NOW + timedelta(hours=5), None, 17)
    assert not stop.update(NOW + timedelta(hours=7), None, 17)
    assert not stop.update(NOW + timedelta(hours=8), 25, 17)  # and is measured for a day again
    assert SummerStop.from_dict(stop.to_dict()) == stop
    assert SummerStop.from_dict(None) == SummerStop()


def test_the_way_home() -> None:
    way = Approach()
    minutes = iter(range(0, 1000, 5))

    def at(distance: float | None) -> bool:
        return way.update(NOW + timedelta(minutes=next(minutes)), distance, 10)

    # working 8 km away is not the way home
    assert not any(at(8) for _ in range(20))
    assert not at(7.5)
    assert at(6) and at(3)
    assert not at(4.1)  # drives past
    assert not at(4.1)


def test_the_way_home_ends_when_nobody_arrives() -> None:
    way = Approach()
    assert not way.update(NOW, 30, 10)
    assert way.update(NOW + timedelta(minutes=30), 9, 10)
    assert way.update(NOW + timedelta(minutes=60), None, 10)
    assert not way.update(NOW + timedelta(minutes=151), None, 10)
    way = Approach()
    way.update(NOW, 30, 10)
    way.update(NOW + timedelta(minutes=30), 9, 10)
    assert not way.update(NOW + timedelta(minutes=151), 9, 10)
    assert not way.update(NOW + timedelta(minutes=156), 9, 10)


def test_no_distance_is_no_way_home() -> None:
    way = Approach()
    assert not way.update(NOW, None, 10)


def test_the_valves_are_exercised_once_a_week() -> None:
    room = RoomControl()
    assert not exercise(room, NOW.replace(hour=9), True, False, None)
    assert not exercise(room, NOW, False, False, None) and not exercise(room, NOW, True, True, None)
    assert exercise(room, NOW, True, False, None)
    assert exercise(room, NOW + timedelta(minutes=3), True, True, None)
    assert not exercise(room, NOW + timedelta(minutes=5), True, False, None)
    assert not exercise(room, NOW + timedelta(days=6), True, False, None)
    assert exercise(room, NOW + timedelta(days=7), True, False, None)
    # a window opened meanwhile ends it
    assert not exercise(room, NOW + timedelta(days=7, minutes=1), False, False, None)


def test_a_valve_that_has_been_open_needs_no_exercise() -> None:
    room = RoomControl()
    assert not exercise(room, NOW, True, False, 100)
    assert not exercise(room, NOW + timedelta(days=5), True, False, 20)
    assert exercise(room, NOW + timedelta(days=7), True, False, 20)
