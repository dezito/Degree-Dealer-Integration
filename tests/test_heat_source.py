"""The pure logic of an extra heat source: prices, when it runs, and what it has saved."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.degree_dealer.heat_source import (
    Conditions,
    HeaterState,
    battmind_slots,
    count,
    decide,
    highest_price,
    hold_back,
    next_cheap,
    price_at,
    sensor_slots,
    stop,
    stuck_on,
    unit_factor,
)

TZ = ZoneInfo("Europe/Copenhagen")
NOW = datetime(2026, 1, 10, 12, 0, tzinfo=TZ)
OK = Conditions(
    running=False, own_thermostat=False, blocked=None, temperature=21.0, target=21.0, max_temperature=23.5,
    price=0.5, highest=0.8, run=timedelta(hours=1), pause=timedelta(hours=1),
)


def minutes(value: float) -> datetime:
    return NOW + timedelta(minutes=value)


def started(**changes) -> HeaterState:  # type: ignore[no-untyped-def]
    state = HeaterState(entity_id="switch.heater")
    assert decide(state, NOW, replace(OK, **changes)) == "on"
    assert decide(state, minutes(5), replace(OK, running=True, **changes)) is None
    return state


@pytest.mark.parametrize(
    ("unit", "factor"),
    [("kr/kWh", 1.0), ("DKK/MWh", 0.001), ("øre/kWh", 0.01), ("ct/kWh", 0.01), ("EUR/kWh", 1.0), ("kWh", None), ("kr", None), (None, None), ("kr/m³", None)],
)
def test_the_unit_of_a_price(unit, factor) -> None:  # type: ignore[no-untyped-def]
    assert unit_factor(unit) == (pytest.approx(factor) if factor else None)


def test_prices_of_a_sensor_in_its_own_unit() -> None:
    attributes = {
        "raw_today": [{"hour": datetime(2026, 1, 10, hour, tzinfo=TZ), "price": 100 - hour} for hour in range(24)],
        "raw_tomorrow": None,
        "prices": "damaged",
    }
    known = sensor_slots(attributes, 0.01, TZ)
    assert len(known) == 24
    assert price_at(known, NOW) == pytest.approx(0.88)
    # the last hour ends: no price, not the last one for ever
    assert price_at(known, NOW + timedelta(hours=12)) is None
    # Nord Pool's rows, with texts and a price missing
    rows = {"raw_today": [{"start": "2026-01-10T12:00:00+01:00", "end": "x", "value": 1.2}, {"start": "2026-01-10T13:00:00+01:00", "value": None}]}
    assert [slot.price for slot in sensor_slots(rows, 1.0, TZ)] == [1.2]


def test_battminds_forecast_is_no_price() -> None:
    rows = [
        {"time": "2026-01-10T12:00:00", "buy": 0.5, "sell": 0.1, "forecast": False},
        {"time": "2026-01-10T12:15:00", "buy": 0.4, "sell": None, "forecast": True},
        {"time": "2026-01-10T12:30:00", "buy": 0.3},
        {"time": "damaged", "buy": 0.1, "forecast": False},
    ]
    known = battmind_slots(rows, TZ)
    assert [slot.price for slot in known] == [0.5]
    assert battmind_slots(None, TZ) == []


def test_quarters_last_a_quarter_and_a_hole_is_no_price() -> None:
    rows = [{"time": f"2026-01-10T{at}:00", "buy": price, "forecast": False} for at, price in (("12:00", 0.5), ("12:15", 0.6), ("15:00", 0.7))]
    known = battmind_slots(rows, TZ)
    assert price_at(known, minutes(16)) == 0.6
    assert price_at(known, minutes(80)) is None


def test_the_next_cheap_period() -> None:
    rows = [
        {"time": f"2026-01-10T{hour:02}:00:00", "buy": price, "forecast": False}
        for hour, price in ((12, 0.9), (13, 1.0), (14, 0.6), (15, 0.7), (16, 0.9), (17, 0.1))
    ]
    known = battmind_slots(rows, TZ)
    start, end, mean = next_cheap(known, NOW, 0.8)  # type: ignore[misc]
    assert (start, end) == (datetime(2026, 1, 10, 14, tzinfo=TZ), datetime(2026, 1, 10, 16, tzinfo=TZ)) and mean == pytest.approx(0.65)
    # in it: what is left of it
    assert next_cheap(known, NOW + timedelta(hours=3), 0.8)[2] == pytest.approx(0.7)  # type: ignore[index]
    assert next_cheap(known, NOW, 0.05) is None
    assert next_cheap([], NOW, 1.0) is None


def test_a_heat_pump_pays_at_a_higher_price() -> None:
    assert highest_price(0.8, 1.0, 0) == pytest.approx(0.8)
    assert highest_price(0.8, 3.0, 5) == pytest.approx(2.28)


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"price": 0.81}, "too_expensive"),
        ({"price": None}, "no_price"),
        ({"temperature": None}, "no_temperature"),
        ({"temperature": 23.5, "target": 24.0}, "too_warm"),
        ({"temperature": 21.1}, "warm_enough"),
        ({"blocked": "window"}, "window"),
        ({"running": None}, "unavailable"),
        ({"running": True}, "manual"),
    ],
)
def test_what_keeps_it_off(changes, reason) -> None:  # type: ignore[no-untyped-def]
    state = HeaterState()
    assert decide(state, NOW, replace(OK, **changes)) is None
    assert state.reason == reason and not state.on


@pytest.mark.parametrize("changes", [{"price": None}, {"temperature": None}, {"blocked": "window"}, {"temperature": 21.5}, {"temperature": 23.5, "target": 25.0}])
def test_what_stops_it_at_once(changes) -> None:  # type: ignore[no-untyped-def]
    state = started()
    assert decide(state, minutes(6), replace(OK, **{"running": True, **changes})) == "off"
    assert hold_back(state) == 0


def test_a_price_that_rises_lets_it_finish_a_short_run() -> None:
    state = started()
    dear = replace(OK, running=True, price=2.0)
    assert decide(state, minutes(10), dear) is None and state.reason == "finishing"
    assert decide(state, minutes(15), dear) == "off" and state.reason == "too_expensive"


def test_the_longest_run_and_the_pause() -> None:
    state = started()
    on = replace(OK, running=True)
    assert decide(state, minutes(55), on) is None
    assert decide(state, minutes(60), on) == "off" and state.reason == "pause"
    assert decide(state, minutes(65), OK) is None and not state.on
    assert decide(state, minutes(119), OK) is None
    assert decide(state, minutes(120), OK) == "on"


def test_no_limit_and_a_heat_pump_have_no_longest_run() -> None:
    state = started(run=timedelta(0))
    assert decide(state, minutes(600), replace(OK, running=True, run=timedelta(0))) is None
    state = started(own_thermostat=True)
    # it holds the target itself: half a degree above does not stop it
    assert decide(state, minutes(600), replace(OK, running=True, own_thermostat=True, temperature=21.6)) is None
    assert decide(state, minutes(605), replace(OK, running=True, own_thermostat=True, temperature=22.0)) == "off"


def test_switched_off_by_hand_it_stays_off_a_while() -> None:
    state = started(pause=timedelta(0))
    quiet = replace(OK, pause=timedelta(0))
    assert decide(state, minutes(10), quiet) is None and state.reason == "by_hand" and not state.on
    assert decide(state, minutes(65), quiet) is None
    assert decide(state, minutes(70), quiet) == "on"


def test_one_that_does_not_switch_on_is_given_up_and_never_left_on_when_it_does_late() -> None:
    state = HeaterState()
    assert [decide(state, minutes(5 * index), OK) for index in range(3)] == ["on"] * 3
    assert decide(state, minutes(15), OK) is None and state.reason == "not_answering"
    # it wakes up: Degree Dealer's own command, taken late
    assert decide(state, minutes(20), replace(OK, running=True)) == "off"
    assert decide(state, minutes(25), OK) is None and not state.on


def test_one_that_does_not_switch_off_is_asked_again() -> None:
    state = started()
    warm = replace(OK, running=True, temperature=22.0)
    assert [decide(state, minutes(10 + 5 * index), warm) for index in range(4)] == ["off"] * 4
    assert stuck_on(state)
    assert decide(state, minutes(30), replace(warm, running=False)) is None
    assert not state.on and not stuck_on(state)


def test_gone_while_it_is_on_it_is_switched_off_when_it_is_back() -> None:
    state = started()
    assert decide(state, minutes(10), replace(OK, running=None)) is None
    assert state.on and hold_back(state) == 0
    assert decide(state, minutes(15), replace(OK, running=True, blocked="window")) == "off"
    assert stop(state, True) == "off"


def test_the_radiators_wait_only_while_it_keeps_the_room_warm() -> None:
    state = HeaterState()
    decide(state, NOW, OK)
    assert hold_back(state) == 0  # not seen on yet
    on = replace(OK, running=True)
    decide(state, minutes(5), on)
    assert hold_back(state) == 1.0
    decide(state, minutes(40), replace(on, temperature=20.0))
    assert hold_back(state) == 1.0
    decide(state, minutes(45), replace(on, temperature=20.2))
    assert hold_back(state) == 0
    decide(state, minutes(50), on)
    assert hold_back(state) == 0  # for the rest of this run


def test_what_it_saves_at_the_price_each_interval_began_with() -> None:
    state = started()
    count(state, minutes(5), True, 0.5, 0.8, 1.0, 1.8, None, False)
    count(state, minutes(15), True, 0.7, 0.8, 1.0, 1.8, None, False)
    count(state, minutes(25), True, 0.7, 0.8, 1.0, 1.8, None, False)
    assert state.total == pytest.approx([0.6, 0.6, 0.36, 0.12], abs=1e-4)
    assert state.estimated and state.months == {"2026-01": state.total}
    # off, and an hour later on again: the hour between is not counted
    count(state, minutes(30), False, 0.5, 0.8, 1.0, 1.8, None, False)
    count(state, minutes(90), True, 0.5, 0.8, 1.0, 1.8, None, False)
    assert state.total[0] == pytest.approx(0.6, abs=1e-4)


def test_a_meter_goes_before_the_label_and_a_new_meter_counts_nothing() -> None:
    state = started()
    for minute, meter in ((5, 100.0), (15, 100.2), (25, 3.0), (35, 3.1)):
        count(state, minutes(minute), True, 0.5, 0.8, 3.0, 1.8, meter, False)
    assert state.total[:2] == pytest.approx([0.3, 0.9]) and state.total[3] == pytest.approx(0.9 * 0.8 - 0.15)
    count(state, minutes(50), True, 0.5, 0.8, 3.0, 0.0, None, False)
    assert state.total[0] == pytest.approx(0.3)  # neither meter nor label


def test_no_price_or_a_gap_counts_nothing() -> None:
    state = started()
    count(state, minutes(5), True, None, 0.8, 1.0, 1.8, None, False)
    count(state, minutes(10), True, 0.5, 0.8, 1.0, 1.8, None, False)
    count(state, minutes(40), True, 0.5, 0.8, 1.0, 1.8, None, False)
    assert state.total == [0.0] * 4


def test_damaged_storage() -> None:
    assert HeaterState.from_dict(None) == HeaterState()
    state = HeaterState.from_dict({"months": {"2026-01": [1, 2], "2026-02": [1, 2, 3, 4]}, "total": "x", "unknown": 1})
    assert state.months == {"2026-02": [1, 2, 3, 4]} and state.total == [0.0] * 4
    assert HeaterState.from_dict(state.to_dict()) == state
    assert NOW.astimezone(UTC) == NOW


@pytest.mark.parametrize(
    ("unit", "currency", "factor"),
    [("DKK/kWh", "DKK", 1.0), ("EUR/kWh", "DKK", None), ("EUR/MWh", "EUR", 0.001), ("kr/kWh", "SEK", 1.0), ("kr/kWh", "EUR", None),
     ("øre/kWh", "DKK", 0.01), ("€/kWh", "DKK", None), ("ct/kWh", "EUR", 0.01), ("dkk/kWh", "DKK", 1.0)],
)
def test_a_price_in_another_currency_is_none(unit, currency, factor) -> None:  # type: ignore[no-untyped-def]
    assert unit_factor(unit, currency) == factor


def test_predicted_prices_of_a_sensor_are_not_used() -> None:
    real, guess = {"hour": "2026-01-10T12:00:00+01:00", "price": 1.0}, {"hour": "2026-01-11T12:00:00+01:00", "price": 0.1}
    assert [slot.price for slot in sensor_slots({"raw_today": [real], "forecast": [{**real, "price": 0.1}, guess]}, 1.0, TZ)] == [1.0]
    for mark in ({"tomorrow_valid": False}, {"forecast_data": True}):
        assert [slot.price for slot in sensor_slots({"raw_today": [real], "raw_tomorrow": [guess], **mark}, 1.0, TZ)] == [1.0]
    assert len(sensor_slots({"raw_today": [real], "raw_tomorrow": [guess], "tomorrow_valid": True}, 1.0, TZ)) == 2


def test_a_quarter_before_a_hole_lasts_a_quarter() -> None:
    times = ("12:00", "12:15", "12:30", "12:45", "13:45", "14:00")
    known = battmind_slots([{"time": f"2026-01-10T{at}:00", "buy": 1.0, "forecast": False} for at in times], TZ)
    assert price_at(known, minutes(59)) == 1.0 and price_at(known, minutes(61)) is None
    # quarters today and hours tomorrow
    rows = [("2026-01-10T23:30:00", 1), ("2026-01-10T23:45:00", 1), ("2026-01-11T00:00:00", 2), ("2026-01-11T01:00:00", 3), ("2026-01-11T02:00:00", 4)]
    known = battmind_slots([{"time": at, "buy": value, "forecast": False} for at, value in rows], TZ)
    assert price_at(known, datetime(2026, 1, 11, 0, 50, tzinfo=TZ)) == 2


def test_the_hour_that_comes_twice() -> None:
    at = ("01:00", "02:00", "02:00", "03:00")
    known = battmind_slots([{"time": f"2026-10-25T{time}:00", "buy": price, "forecast": False} for price, time in enumerate(at)], TZ)
    first = datetime(2026, 10, 25, 0, 0, tzinfo=UTC)
    assert [price_at(known, first + timedelta(minutes=60 * index - 30)) for index in range(4)] == [0, 1, 2, 3]


def test_it_does_not_start_at_the_highest_room_temperature() -> None:
    state = HeaterState()
    assert decide(state, NOW, replace(OK, temperature=23.4, target=24.0)) is None and state.reason == "too_warm"
    assert decide(state, NOW, replace(OK, temperature=23.2, target=24.0)) == "on"


def test_a_command_taken_late_is_undone_once_only() -> None:
    state = HeaterState(rest_until=minutes(60).isoformat(), rest_reason="not_answering")
    assert decide(state, NOW, replace(OK, running=True)) == "off"
    assert decide(state, minutes(5), OK) is None
    assert decide(state, minutes(10), replace(OK, running=True)) is None and state.reason == "manual"
