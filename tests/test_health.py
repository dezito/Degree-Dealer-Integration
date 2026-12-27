"""Faults and hints: radiators, valves, slower heating, extra heat, airing, repeated changes, learning."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from custom_components.degree_dealer.health import (
    add_heat_up,
    airing,
    extra_heat,
    learning_state,
    slower,
    suggest,
    valve_faults,
    water,
    watch_valve,
)
from custom_components.degree_dealer.learning import RoomLearner
from custom_components.degree_dealer.model import heat_by_month

NOW = datetime(2026, 1, 14, 12, 0, tzinfo=UTC)  # a Wednesday
STEP = timedelta(minutes=5)
TRV = "climate.trv"


def _run(state: dict, start: datetime, hours: float, demand: float | None, thermostat, room: float | None = 18.0, **kwargs) -> tuple[dict, datetime]:
    """thermostat: its reading, or a function of the hours passed."""
    arguments = {"cold": True, "supply": 50.0, "paused": False, "lowest": demand, "lit": False, **kwargs}
    now = start
    for step in range(int(hours * 12) + 1):
        now = start + step * STEP
        value = thermostat(step / 12) if callable(thermostat) else thermostat
        state = watch_valve(
            state, now, arguments["lowest"], demand, {TRV: value}, room, arguments["cold"], arguments["supply"], arguments["paused"], arguments["lit"]
        )
    return state, now + STEP


def _known() -> tuple[dict, datetime]:
    """A thermostat that has followed its radiator, now closed and cold."""
    state, now = _run({}, NOW, 1.5, 0, 18.0)
    state, now = _run(state, now, 0.5, 60, lambda hours: 18 + 8 * hours)
    assert state["near"] == [TRV]
    return _run(state, now, 1.5, 0, 18.0)


def test_a_radiator_that_stays_cold_is_found_and_cleared() -> None:
    state, now = _known()
    state, now = _run(state, now, 2.5, 100, 18.1)
    assert valve_faults(state, "cold") == []  # once is not enough
    state, now = _run(state, now, 2.0, 100, 18.1)
    assert valve_faults(state, "cold") == [TRV]
    # bled: it warms up, also while the valve stays open
    warm, _ = _run(state, now, 0.2, 100, 19.0)
    assert valve_faults(warm, "cold") == []
    # or after a gap, half open: far above the room, or the room at its setpoint
    warm, _ = _run(state, now + timedelta(hours=9), 0.2, 40, 24.0)
    assert valve_faults(warm, "cold") == []
    warm, _ = _run(state, now + timedelta(hours=9), 0.2, 40, 18.0, room=None, cold=False)
    assert valve_faults(warm, "cold") == []


@pytest.mark.parametrize(
    ("thermostat", "kwargs"),
    [
        (lambda hours: 18 + hours, {}),  # warms up
        (18.0, {"supply": 22.0}),  # no hot water
        (18.0, {"supply": None}),
        (18.0, {"paused": True}),  # a window is open
        (18.0, {"cold": False}),
        (18.0, {"lowest": 0.0}),  # one of two valves is closed
        (18.0, {"lowest": None}),  # "heating", but not how much
    ],
)
def test_a_radiator_that_cannot_be_judged_is_no_fault(thermostat, kwargs) -> None:
    state, now = _known()
    state, _ = _run(state, now, 9, 100, thermostat, **kwargs)
    assert valve_faults(state, "cold") == []


def test_floor_heating_with_a_wall_thermostat_is_no_cold_radiator() -> None:
    state, now = {}, NOW
    for _ in range(4):
        state, now = _run(state, now, 3, 0, 19.0)
        state, now = _run(state, now, 9, 100, lambda hours: 19 + 0.05 * hours)
    assert valve_faults(state, "cold") == []


def test_a_radiator_not_known_to_be_cold_is_not_judged() -> None:
    state, now = _known()
    # already open when first seen after a gap
    after, _ = _run(state, now + timedelta(hours=5), 9, 100, 26.0)
    assert valve_faults(after, "cold") == []
    # closed for ten minutes only: still warm from before
    state, now = _run(state, now, 1, 100, 26.0)
    state, now = _run(state, now + timedelta(hours=4), 1, 100, 26.0)
    state, now = _run(state, now, 0.1, 0, 26.0)
    state, _ = _run(state, now, 9, 100, 26.2)
    assert valve_faults(state, "cold") == []


def test_a_restart_in_between_is_no_fault() -> None:
    state, now = _known()
    state, now = _run(state, now, 2.5, 100, 18.0)
    state, _ = _run(state, now + timedelta(hours=4), 9, 100, 18.0)
    assert valve_faults(state, "cold") == []


def _closings(count: int, usual: float) -> tuple[dict, datetime]:
    """count normal closings: the thermostat settles usual K above a room of 21 °C."""
    state, now = _known()
    for _ in range(count):
        state, now = _run(state, now, 0.5, 60, 28.0, room=21.0)
        state, now = _run(state, now, 7, 0, lambda hours: max(28 - 4 * hours, 21 + usual), room=21.0)
    return state, now


@pytest.mark.parametrize("left", [27.0, 24.0])
def test_a_valve_that_does_not_close_is_found_and_cleared(left) -> None:
    state, now = _closings(3, 0.5)
    assert valve_faults(state, "leak") == []
    state, now = _run(state, now, 0.5, 60, 28.0, room=21.0)
    state, now = _run(state, now, 4.2, 0, lambda hours: max(28 - 4 * hours, left), room=21.0)
    assert valve_faults(state, "leak") == []
    state, now = _run(state, now, 2.2, 0, left, room=21.0)
    assert valve_faults(state, "leak") == [TRV]
    state, now = _run(state, now, 0.5, 60, 28.0, room=21.0)
    state, now = _run(state, now, 7, 0, lambda hours: max(28 - 4 * hours, 21.5), room=21.0)
    assert valve_faults(state, "leak") == []


def test_what_is_no_leak() -> None:
    # by day: the sun on the thermostat
    state, now = _closings(3, 0.5)
    state, now = _run(state, now, 0.5, 60, 28.0, room=21.0)
    assert valve_faults(_run(state, now, 9, 0, 24.0, room=21.0, lit=True)[0], "leak") == []
    # no sensor of the room's own
    assert valve_faults(_run(state, now, 9, 0, 24.0, room=None)[0], "leak") == []
    # behind a curtain: always 1.8 K above the room, or so high that it is never learnt
    for usual in (1.8, 2.5):
        assert valve_faults(_closings(6, usual)[0], "leak") == []


def _heat_ups(before: float, recent: float, outdoor: float = 2.0, how: str = "own") -> list:
    entries: list = []
    for days in range(50, 0, -2):
        entries = add_heat_up(entries, NOW - timedelta(days=days), before if days > 14 else recent, outdoor if days <= 14 else 2.0, how)
    return entries


def test_slower_heating() -> None:
    assert slower(_heat_ups(1.0, 0.7), NOW) == 30
    assert slower(_heat_ups(1.0, 0.85), NOW) is None
    assert slower(_heat_ups(1.0, 0.7, outdoor=-8.0), NOW) is None  # far colder than before
    assert slower(_heat_ups(1.0, 0.7)[-10:], NOW) is None  # too few before
    assert slower([], NOW) is None
    assert slower(_heat_ups(1.0, 0.7, how="controlled"), NOW) is None
    # heated up in another way than before
    assert slower([[*entry[:3], "direct" if index < 18 else "steps"] for index, entry in enumerate(_heat_ups(1.0, 0.7))], NOW) is None
    assert all(NOW - datetime.fromisoformat(entry[0]) <= timedelta(days=60) for entry in add_heat_up(_heat_ups(1, 1), NOW, 1, None, "own"))


def _extra(state: dict, now: datetime, temperature, humidity=45.0, closed=True, valve=None, window=False, sources=("sensor.a",)) -> dict:
    return extra_heat(state, now, temperature, humidity, closed, valve, window, list(sources))


def _stove(**kwargs) -> dict:
    return _extra(_extra(_extra({}, NOW, 21.0), NOW + STEP, 21.4), NOW + 2 * STEP, 21.7, **kwargs)


def test_a_stove_pauses_until_an_hour_after_the_last_rise() -> None:
    state = _stove()
    assert state["kind"] == "heat"
    for step in range(3, 40):
        state = _extra(state, NOW + step * STEP, 21.7 + step * 0.05)
        assert state.get("since")
    end = NOW + 39 * STEP
    assert _extra(state, end + timedelta(minutes=40), 23.0).get("since")
    # still far above its setpoint: the cooling of the night can be measured again
    assert not _extra(state, end + timedelta(minutes=70), 23.0).get("since")
    assert not _extra(state, NOW + timedelta(hours=25), 30.0).get("since")  # at most a day


def test_one_step_of_a_whole_degree_sensor_is_no_stove() -> None:
    assert not _extra(_extra({}, NOW, 21.0), NOW + STEP, 22.0).get("since")


def test_a_shower_pauses_for_an_hour() -> None:
    state = _extra(_extra({}, NOW, 22.0), NOW + STEP, 22.0, 60.0)
    assert state["kind"] == "shower"
    assert _extra(state, NOW + timedelta(minutes=50), 22.0, 70.0).get("since")
    assert not _extra(state, NOW + timedelta(minutes=70), 22.0, 70.0).get("since")


@pytest.mark.parametrize("kwargs", [{"valve": NOW}, {"closed": False}, {"window": True}, {"sources": ("sensor.b",)}])
def test_a_rise_that_is_explained_is_no_extra_heat(kwargs) -> None:
    assert not _stove(**kwargs).get("since")


def test_a_closed_window_is_no_extra_heat() -> None:
    state = _extra({}, NOW, 17.0, window=True)
    assert not _extra(state, NOW + STEP, 18.5).get("since")


def test_the_room_learner_measures_nothing_meanwhile() -> None:
    room = RoomLearner()
    room.update(NOW, 18.0, 21.0, 100.0, 2.0, night=False)
    assert room.heating
    room.update(NOW + STEP, 18.0, 21.0, 100.0, 2.0, night=False, extra=True)
    assert room.heating is None and room.cooling is None
    assert room.cold_since  # the room is still cold


def test_no_progress_and_stored_state() -> None:
    room = RoomLearner()
    for step in range(30):
        room.update(NOW + step * STEP, 18.0, 21.0, 100.0, 2.0, night=False)
    now = NOW + 30 * STEP
    assert room.no_progress(now)
    room = RoomLearner.from_dict(room.to_dict())
    assert room.no_progress(now)
    room.update(now, 18.4, 21.0, 100.0, 2.0, night=False)
    assert not room.no_progress(now)
    assert not RoomLearner().no_progress(now)
    # Home Assistant was away for hours: not known
    room = RoomLearner()
    room.update(NOW, 18.0, 21.0, 100.0, 2.0, night=False)
    room.update(NOW + timedelta(hours=5), 18.0, 21.0, 100.0, 2.0, night=False)
    assert not room.no_progress(NOW + timedelta(hours=5))


def test_airing() -> None:
    dry, humid = water(5.0, 80.0), water(20.0, 80.0)
    assert dry == pytest.approx(5.4, abs=0.2)
    assert airing(21.0, 65.0, False, dry) == {"helps": True, "drier": pytest.approx(6.5, abs=0.3)}
    assert airing(21.0, 65.0, False, humid)["helps"] is False
    assert airing(21.0, 50.0, False, dry) is None
    assert airing(21.0, 50.0, True, dry)["helps"] is True
    assert airing(21.0, 65.0, True, None) is None
    assert airing(21.0, None, True, dry) is None


def _change(days: int, hour: int, minute: int, target: float) -> list:
    return [(NOW - timedelta(days=days)).replace(hour=hour, minute=minute).isoformat(), target]


def test_suggestions() -> None:
    changes = [_change(1, 6, 0, 22.0), _change(2, 6, 20, 22.1), _change(5, 5, 50, 21.9)]  # Tue, Mon, Fri
    assert suggest(changes, NOW) == {"weekend": False, "time": "06:00", "temperature": 22.0, "count": 3}
    assert suggest(changes[:2] + [_change(2, 6, 5, 22.0)], NOW) is None  # two dates only
    assert suggest(changes[:2] + [_change(4, 6, 0, 22.0)], NOW) is None  # a Saturday
    assert suggest(changes[:2] + [_change(5, 12, 0, 22.0)], NOW) is None
    assert suggest(changes[:2] + [_change(5, 6, 0, 20.0)], NOW) is None
    assert suggest(changes, NOW + timedelta(days=10)) is None  # not done any more
    assert suggest([["broken", 22.0]], NOW) is None
    assert suggest([[stamp, 21.11] for stamp, _ in changes], NOW)["temperature"] == 21.1  # 70 °F stays 70


def test_learning_state() -> None:
    def state(temperature=22.0, setpoint=18.0, demand=0.0, outdoor=2.0, night=True, window=False, extra=False, cooling=None, heating=None):
        return learning_state(temperature, setpoint, demand, outdoor, night, 0.5, window, extra, cooling, heating)

    assert state(temperature=None) == "no_temperature"
    assert state(window=True) == "window"
    assert state(extra=True) == "extra_heat"
    assert state(heating={"start": 1}) == "measuring_heating"
    assert state(cooling={"start": 1}) == "measuring_cooling"
    assert state(cooling={"dropped": True}) == "warmed_up"
    assert state(setpoint=None) == "no_setpoint"
    assert state(demand=None) == "no_demand"
    assert state(outdoor=None) == "no_outdoor"
    assert state(night=False) == "night"
    assert state(setpoint=22.0) == "setpoint"
    assert state(demand=60.0) == "valve"


def test_heat_by_month() -> None:
    # 100 W/K = 2.4 kWh per K and day, and 5 kWh a day of base load: the same house in a cold and a mild month
    def days(year: int, month: int, count: int, difference: float, factor: float = 2.4) -> list:
        return [(date(year, month, day), difference, 5 + factor * difference) for day in range(1, count + 1)]

    months = heat_by_month(days(2025, 1, 20, 20.0) + days(2025, 4, 20, 10.0) + days(2026, 1, 20, 14.0, 2.16) + days(2026, 2, 5, 20.0), 5.0)
    rows = {row["month"]: row for row in months}
    assert rows["2025-01"] == {"month": "2025-01", "days": 20, "kwh": 1060, "degree_days": 400, "per_degree_day": 2.4, "change": None}
    assert rows["2025-04"]["per_degree_day"] == 2.4
    assert rows["2026-01"]["change"] == -10
    assert rows["2026-02"]["per_degree_day"] is None  # five days
    assert heat_by_month([]) == []


def test_another_room_sensor_starts_the_usual_over() -> None:
    state, now = _closings(3, 0.5)
    state = {**state, "sources": ["sensor.old"], "leak": {TRV: 2}}
    state = watch_valve(state, now, 0, 0, {TRV: 21.5}, 19.0, False, 50.0, False, False, ["sensor.new"])
    assert state["rest"] == {} and state["leak"] == {} and state["near"] == [TRV]
    again = watch_valve(state, now, 0, 0, {TRV: 21.5}, None, False, 50.0, False, False, [])
    assert again["sources"] == ["sensor.new"]  # a sensor gone for a moment is no other sensor


def test_a_repaired_valve_that_stays_closed_clears() -> None:
    state, now = _closings(3, 0.5)
    state = {**state, "leak": {TRV: 2}}
    # a restart in between: not seen open since
    state, now = _run(state, now + timedelta(hours=2), 5, 0, 21.5, room=21.0)
    assert valve_faults(state, "leak") == []


def test_a_room_that_cools_in_the_night_is_still_judged() -> None:
    state, now = _closings(3, 0.5)
    state, now = _run(state, now, 0.5, 60, 28.0, room=21.0)
    for step in range(12 * 7):
        room = 21.0 - 0.3 * step / 12
        state = watch_valve(state, now + step * STEP, 0, 0, {TRV: room + 3}, room, False, 50.0, False)
    assert valve_faults(state, "leak") == [TRV]


def test_heating_does_not_prolong_the_extra_heat() -> None:
    state = _stove()
    for step in range(3, 20):
        state = _extra(state, NOW + step * STEP, 21.7 + step * 0.1, closed=False, valve=NOW + step * STEP)
    assert not state.get("since")
