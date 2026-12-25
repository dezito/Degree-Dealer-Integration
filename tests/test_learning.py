"""Learning the house: daily records, cooling time constant and heat-up rate."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
import math
from zoneinfo import ZoneInfo

import pytest

from custom_components.degree_dealer.learning import HouseLearner, RoomLearner
from custom_components.degree_dealer.nights import learnt_heat_up

TZ = ZoneInfo("Europe/Copenhagen")
STEP = timedelta(minutes=5)


def test_room_learns_time_constant_from_a_night_without_heating() -> None:
    room = RoomLearner()
    tau, outdoor = 60.0, 0.0
    start = datetime(2026, 11, 2, 22, 0, tzinfo=TZ)
    for step in range(5 * 12):  # 5 hours
        now = start + step * STEP
        temp = outdoor + 21 * math.exp(-(step * STEP).total_seconds() / 3600 / tau)
        room.update(now, temp, 17.0, 0.0, outdoor, night=True)
    room.update(start + 61 * STEP, 18.0, 21.0, 100.0, outdoor, night=True)  # heating starts again
    assert room.time_constant == pytest.approx(tau, rel=0.02)
    assert room.time_constant_samples == 1


def test_a_room_held_at_its_setpoint_learns_no_time_constant() -> None:
    # setpoint 21 °C: the thermostat keeps the room around it with the valve mostly closed, so
    # the slow drift says nothing about how the house cools (it gave time constants near 100 h)
    room = RoomLearner()
    start = datetime(2026, 11, 2, 22, 0, tzinfo=TZ)
    for step in range(5 * 12):
        room.update(start + step * STEP, 21.25 - step * 0.007, 21.0, 0.0, 0.0, night=True)
    room.update(start + 61 * STEP, 20.6, 21.0, 100.0, 0.0, night=True)
    assert room.time_constant is None
    assert room.time_constant_samples == 0


def test_a_room_that_warms_up_drops_the_measurement() -> None:
    room = RoomLearner()
    outdoor = 0.0
    start = datetime(2026, 11, 2, 22, 0, tzinfo=TZ)
    room.update(start - STEP, 21.0, 21.0, 60.0, outdoor, night=True)  # the valve is still open
    for step in range(6 * 12):
        hours = step / 12
        temp = outdoor + 21 * math.exp(-hours / 60.0)
        if 24 <= step < 30:
            temp += 0.3  # half an hour of something heating the room
        room.update(start + step * STEP, temp, 17.0, 0.0, outdoor, night=True)
    room.update(start + 73 * STEP, 18.0, 21.0, 100.0, outdoor, night=True)  # heating starts again
    # the cooling before and after it is not learnt either
    assert room.time_constant is None
    assert room.curve_samples == 0
    # the next night learns again
    night = start + timedelta(days=1)
    for step in range(5 * 12):
        room.update(night + step * STEP, outdoor + 21 * math.exp(-step / 12 / 60.0), 17.0, 0.0, outdoor, night=True)
    room.update(night + 61 * STEP, 18.0, 21.0, 100.0, outdoor, night=True)
    assert room.time_constant == pytest.approx(60.0, rel=0.02)


def test_a_rise_in_the_first_half_hour_is_the_radiator_cooling_down() -> None:
    # the setpoint just dropped and the radiator still warms the sensor: not a reason to drop it
    room = RoomLearner()
    start = datetime(2026, 11, 2, 22, 0, tzinfo=TZ)
    for step in range(5 * 12):
        temp = 21 * math.exp(-step / 12 / 60.0)
        if step in (2, 3):
            temp += 0.3
        room.update(start + step * STEP, temp, 17.0, 0.0, 0.0, night=True)
    room.update(start + 61 * STEP, 18.0, 21.0, 100.0, 0.0, night=True)
    assert room.time_constant == pytest.approx(60.0, rel=0.02)


def test_a_room_without_a_setpoint_learns_no_time_constant() -> None:
    # without a setpoint there is no telling whether the thermostat lets the room cool
    room = RoomLearner()
    start = datetime(2026, 11, 2, 22, 0, tzinfo=TZ)
    for step in range(5 * 12):
        room.update(start + step * STEP, 21 * math.exp(-step / 12 / 60.0), None, 0.0, 0.0, night=True)
    room.update(start + 61 * STEP, 18.0, 21.0, 100.0, 0.0, night=True)
    assert room.time_constant is None


def test_a_dropped_measurement_survives_a_restart() -> None:
    room = RoomLearner()
    start = datetime(2026, 11, 2, 22, 0, tzinfo=TZ)
    for step in range(3 * 12):
        temp = 21 * math.exp(-step / 12 / 60.0) + (0.3 if step == 30 else 0.0)
        room.update(start + step * STEP, temp, 17.0, 0.0, 0.0, night=True)
    assert room.cooling is not None and room.cooling["dropped"]
    room = RoomLearner.from_dict(room.to_dict())
    for step in range(36, 5 * 12):
        room.update(start + step * STEP, 21 * math.exp(-step / 12 / 60.0), 17.0, 0.0, 0.0, night=True)
    room.update(start + 61 * STEP, 18.0, 21.0, 100.0, 0.0, night=True)
    assert room.time_constant is None
    assert room.cooling is None


def test_one_sensor_step_up_does_not_drop_the_measurement() -> None:
    room = RoomLearner()
    start = datetime(2026, 11, 2, 22, 0, tzinfo=TZ)
    for step in range(5 * 12):
        temp = 21 * math.exp(-step / 12 / 60.0)
        if step == 30:
            temp += 0.1  # the sensor flickers one step
        room.update(start + step * STEP, temp, 17.0, 0.0, 0.0, night=True)
    room.update(start + 61 * STEP, 18.0, 21.0, 100.0, 0.0, night=True)
    assert room.time_constant == pytest.approx(60.0, rel=0.02)


def test_open_window_cancels_the_episode() -> None:
    room = RoomLearner()
    start = datetime(2026, 11, 2, 22, 0, tzinfo=TZ)
    for step in range(4 * 12):
        temp = 21 - step * 0.02
        room.update(start + step * STEP, temp, 17.0, 0.0, 0.0, night=True, paused=step == 30)
    room.update(start + 50 * STEP, 19.0, 21.0, 100.0, 0.0, night=True)
    assert room.time_constant is None


def test_room_learns_heat_up_rate() -> None:
    room = RoomLearner()
    start = datetime(2026, 11, 3, 5, 0, tzinfo=TZ)
    for step in range(13):  # one hour from 19 to 21 °C
        room.update(start + step * STEP, 19 + step * 2 / 12, 21.0, 100.0, 0.0, night=False)
    room.update(start + 13 * STEP, 21.0, 21.0, 20.0, 0.0, night=False)
    # the episode ends when the room is within 0.3 K of the setpoint
    assert room.heat_up_rate == pytest.approx(2.0)


def test_cold_minutes() -> None:
    room = RoomLearner()
    now = datetime(2026, 11, 3, 8, 0, tzinfo=TZ)
    room.update(now, 19.0, 21.0, 100.0, 0.0, night=False)
    assert room.cold_minutes(now + timedelta(minutes=40)) == pytest.approx(40)
    room.update(now + timedelta(minutes=45), 21.0, 21.0, 30.0, 0.0, night=False)
    assert room.cold_minutes(now + timedelta(minutes=50)) == 0


def test_daily_records_give_heat_loss_samples_with_meter_lag() -> None:
    house = HouseLearner()
    start = datetime(2026, 11, 1, 0, 0, tzinfo=TZ)
    meter = 1000.0
    for day in range(5):
        for step in range(288):
            now = start + timedelta(days=day) + step * STEP
            house.add_sample(now, {"indoor": 21.0, "outdoor": 1.0 + day}, meter)
        meter += 50 + day  # energy of the day is known at the end of it
    house.add_sample(start + timedelta(days=5), {"indoor": 21.0, "outdoor": 6.0}, meter)
    assert len(house.days) == 5
    samples = house.heat_loss_samples(0)
    # day 1 (outdoor 2 °C) used 51 kWh
    assert samples[0] == (19.0, 51.0)
    # with one day lag the 51 kWh that arrived on day 1 belong to day 0 (outdoor 1 °C)
    assert house.heat_loss_samples(1)[0] == (20.0, 51.0)


def test_a_day_whose_outdoor_temperature_stopped_is_no_heat_loss_day() -> None:
    house = HouseLearner()
    start = datetime(2026, 11, 1, 0, 0, tzinfo=TZ)
    # the outdoor temperature lost from this sample of the day on (a weather entity that stopped):
    # at 14:00, at 17:30 (210, more than MIN_DAY_SAMPLES but not 80 % of 288), at 19:15 (231) and never
    lost = [168, 210, 231, 288]
    for day, until in enumerate(lost):
        for step in range(288):
            outdoor = None if step >= until else 1.0 + day
            house.add_sample(start + timedelta(days=day) + step * STEP, {"indoor": 21.0, "outdoor": outdoor}, None)
    house.add_sample(start + timedelta(days=4), {"indoor": 21.0, "outdoor": 5.0}, None)
    house.add_meter_days({f"2026-11-0{day}": 60.0 for day in range(1, 5)})
    assert [day["outdoor_samples"] for day in house.days] == lost
    assert [day for day, *_ in house.heat_loss_days()] == [date(2026, 11, 3), date(2026, 11, 4)]
    # the statistics' days and days stored by an earlier version have no count: still used
    for day in house.days:
        del day["outdoor_samples"]
    assert len(house.heat_loss_days()) == 4


def test_dated_meter_days_beat_the_meter_lag() -> None:
    house = HouseLearner()
    start = datetime(2026, 11, 1, 0, 0, tzinfo=TZ)
    for day in range(3):
        for step in range(288):
            house.add_sample(start + timedelta(days=day) + step * STEP, {"indoor": 21.0, "outdoor": 1.0 + day}, None)
    house.add_sample(start + timedelta(days=3), {"indoor": 21.0, "outdoor": 4.0}, None)
    house.add_meter_days({"2026-11-01": 60.0, "2026-11-02": 55.0})
    house.add_meter_days({"2026-11-02": 56.0})  # the utility corrected the day
    # each dated value belongs to its own day, whatever the configured lag; 3 Nov has no value
    assert house.heat_loss_samples(2) == [(20.0, 60.0), (19.0, 56.0)]
    restored = HouseLearner.from_dict(house.to_dict())
    assert restored.meter_days == house.meter_days
    # stores from before dated meter days still load
    assert HouseLearner.from_dict({}).meter_days == {}


def test_setpoint_margin_decides_when_a_room_is_cold() -> None:
    now = datetime(2026, 11, 3, 8, 0, tzinfo=TZ)
    room = RoomLearner()
    room.update(now, 21.6, 22.0, 30.0, 0.0, night=False, margin=0.5)
    assert room.cold_since is None  # 0.4 K below: reached within a 0.5 K margin
    room.update(now + STEP, 21.6, 22.0, 30.0, 0.0, night=False, margin=0.3)
    assert room.cold_since is not None


def test_room_learns_both_cooling_stages_from_the_moment_the_valve_closes() -> None:
    room = RoomLearner()
    outdoor = 3.0
    start = datetime(2026, 11, 2, 22, 0, tzinfo=TZ)
    room.update(start - STEP, 23.0, 22.0, 60.0, outdoor, night=True)  # the valve is still open
    for step in range(7 * 12 + 1):  # 7 hours with the valve closed
        hours = step / 12
        temp = outdoor + 19.0 * math.exp(-hours / 150) + 1.0 * math.exp(-hours / 1.0)
        room.update(start + step * STEP, temp, 17.0, 0.0, outdoor, night=True)
    room.update(start + 85 * STEP, 19.0, 22.0, 100.0, outdoor, night=True)  # heating starts again
    assert room.fast_drop == pytest.approx(1.0, abs=0.1)
    # 1 K of the 20 K the room started above outdoor
    assert room.fast_drop_ratio == pytest.approx(0.05, abs=0.005)
    assert room.fast_time_constant == 1.0
    assert room.slow_time_constant == pytest.approx(150, rel=0.1)
    assert (room.curve_samples, room.slow_time_constant_samples) == (1, 1)
    # the single time constant mixes both stages and comes out shorter than the slow one
    assert room.time_constant is not None and room.time_constant < 150
    restored = RoomLearner.from_dict(room.to_dict())
    assert restored.slow_time_constant == room.slow_time_constant


def test_single_time_constant_uses_the_outdoor_mean_after_settling() -> None:
    # a warm outdoor reading in the first half hour (the settling time) must not count
    room = RoomLearner()
    tau, outdoor = 60.0, 0.0
    start = datetime(2026, 11, 2, 22, 0, tzinfo=TZ)
    for step in range(5 * 12):
        hours = step / 12
        temp = outdoor + 21 * math.exp(-hours / tau)
        room.update(start + step * STEP, temp, 17.0, 0.0, 10.0 if hours < 0.5 else outdoor, night=True)
    room.update(start + 61 * STEP, 18.0, 21.0, 100.0, outdoor, night=True)
    assert room.time_constant == pytest.approx(tau, rel=0.02)


def test_episode_stored_before_curves_still_gives_the_single_time_constant() -> None:
    start = datetime(2026, 11, 2, 22, 0, tzinfo=TZ)
    old = {"start": start.isoformat(), "t0": None, "temp0": None, "outdoor_sum": 0.0, "outdoor_count": 0}
    room = RoomLearner.from_dict({"cooling": old})
    for step in range(1, 5 * 12):
        room.update(start + step * STEP, 21 * math.exp(-step / 12 / 60.0), 17.0, 0.0, 0.0, night=True)
    room.update(start + 61 * STEP, 18.0, 21.0, 100.0, 0.0, night=True)
    assert room.time_constant == pytest.approx(60.0, rel=0.02)
    assert room.curve_samples == 0


def test_implausible_fast_drop_is_not_learnt() -> None:
    room = RoomLearner()
    outdoor = 3.0
    start = datetime(2026, 11, 2, 22, 0, tzinfo=TZ)
    room.update(start - STEP, 25.0, 22.0, 60.0, outdoor, night=True)
    for step in range(7 * 12 + 1):
        hours = step / 12
        temp = outdoor + 15.0 * math.exp(-hours / 150) + 6.0 * math.exp(-hours / 1.0)
        room.update(start + step * STEP, temp, 17.0, 0.0, outdoor, night=True)
    room.update(start + 85 * STEP, 17.0, 22.0, 100.0, outdoor, night=True)
    assert room.curve_samples == 0
    assert room.fast_drop is None


def test_no_curve_when_the_valve_was_not_seen_closing() -> None:
    # the valve closed before the night window started: the fast stage happened unseen
    room = RoomLearner()
    outdoor = 3.0
    start = datetime(2026, 11, 2, 22, 0, tzinfo=TZ)
    room.update(start - STEP, 22.5, 22.0, 0.0, outdoor, night=False)
    for step in range(7 * 12 + 1):
        hours = step / 12
        room.update(start + step * STEP, outdoor + 19.0 * math.exp(-hours / 150), 17.0, 0.0, outdoor, night=True)
    room.update(start + 85 * STEP, 19.0, 22.0, 100.0, outdoor, night=True)
    assert room.curve_samples == 0
    assert room.time_constant == pytest.approx(150, rel=0.05)


def test_valve_seen_open_long_ago_gives_no_curve() -> None:
    # the temperature sensor was gone while the valve closed: hour 0 would be after the fast stage
    room = RoomLearner()
    outdoor = 3.0
    start = datetime(2026, 11, 2, 22, 0, tzinfo=TZ)
    room.update(start - timedelta(hours=2), 23.0, 22.0, 60.0, outdoor, night=True)
    for step in range(7 * 12 + 1):
        hours = step / 12
        room.update(start + step * STEP, outdoor + 19.0 * math.exp(-hours / 150), 17.0, 0.0, outdoor, night=True)
    room.update(start + 85 * STEP, 19.0, 22.0, 100.0, outdoor, night=True)
    assert room.curve_samples == 0


def test_an_open_window_forgets_the_open_valve() -> None:
    room = RoomLearner()
    start = datetime(2026, 11, 2, 22, 0, tzinfo=TZ)
    room.update(start, 23.0, 22.0, 60.0, 3.0, night=True)
    assert RoomLearner.from_dict(room.to_dict()).valve_open_at == start.isoformat()
    room.update(start + STEP, 22.9, 22.0, 0.0, 3.0, night=True, paused=True)
    assert room.valve_open_at is None


def test_learner_survives_a_restart() -> None:
    house = HouseLearner()
    house.room("living").time_constant = 42.0
    house.update_comfort(21.0)
    house.meter_per_day = "sensor.energy_used"
    house.last_tariff = {"annual_return": 32.2, "penalty_temperature": 39.3, "penalty_rate": 0.006562}
    restored = HouseLearner.from_dict(house.to_dict())
    assert restored.time_constant() == 42.0
    assert restored.comfort == 21.0
    assert restored.meter_per_day == "sensor.energy_used"
    assert restored.last_tariff == house.last_tariff
    assert HouseLearner.from_dict({}).meter_per_day is None


def test_comfort_waits_for_steady_setpoints() -> None:
    house = HouseLearner()
    evening = datetime(2026, 11, 2, 18, 0, tzinfo=TZ)
    house.track_setpoint(evening, 23.0)
    assert house.setpoint_steady(evening)  # nothing changed yet
    # down for the night, then a gradual heat-up from 07:00 in half degrees
    house.track_setpoint(evening + timedelta(hours=3), 22.0)
    morning = evening + timedelta(hours=13)
    for step, setpoint in enumerate((22.5, 23.0)):
        house.track_setpoint(morning + timedelta(minutes=40 * step), setpoint)
        assert not house.setpoint_steady(morning + timedelta(minutes=40 * step))
    last_step = morning + timedelta(minutes=40)
    assert not house.setpoint_steady(last_step + timedelta(hours=2, minutes=55))
    assert house.setpoint_steady(last_step + timedelta(hours=3))
    # rounding noise is no change, a missing mean is ignored
    house.track_setpoint(last_step + timedelta(hours=4), 23.02)
    house.track_setpoint(last_step + timedelta(hours=4), None)
    assert house.setpoint_changed == last_step.isoformat()
    restored = HouseLearner.from_dict(house.to_dict())
    assert (restored.setpoint_last, restored.setpoint_changed) == (23.02, last_step.isoformat())
    broken = HouseLearner.from_dict({"setpoint_last": "x", "setpoint_changed": 5})
    assert (broken.setpoint_last, broken.setpoint_changed) == (None, None)
    assert broken.setpoint_steady(last_step)


def test_house_heat_up_rate_comes_from_the_nights_not_the_rooms() -> None:
    house = HouseLearner()
    house.room("living").heat_up_rate = 2.0
    now = datetime(2026, 1, 10, 12, tzinfo=UTC)
    assert learnt_heat_up(house.nights, now) is None
    house.nights = [
        {"valid": True, "heat_up_rate": rate, "end": (now - timedelta(days=1)).isoformat()} for rate in (0.8, 0.9, 1.0)
    ]
    assert learnt_heat_up(house.nights, now).rate == pytest.approx(0.85)
