"""The pure heating model."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, time, timedelta
import math
from zoneinfo import ZoneInfo

import pytest

from custom_components.degree_dealer.model import (
    ReturnTariff,
    RoomDemand,
    SetbackInputs,
    advise_return_limit,
    advise_supply,
    cooling_time_constant,
    fit_cooling_curve,
    fit_heat_loss,
    forecast_at,
    forecast_mean,
    in_window,
    next_window,
    night_outdoor,
    plan_setback,
    recovery_offset,
    return_tariff_cost,
    simulate_setback,
)

TZ = ZoneInfo("Europe/Copenhagen")


def test_fit_heat_loss_finds_ua_and_base_load() -> None:
    # UA 200 W/K = 4.8 kWh per K per day, 6 kWh hot water per day
    samples = [(dt, 4.8 * dt + 6) for dt in (8, 10, 12, 14, 16, 18, 20)]
    fit = fit_heat_loss(samples)
    assert fit is not None
    assert fit.ua == pytest.approx(200, rel=1e-6)
    assert fit.base_kwh_per_day == pytest.approx(6, rel=1e-6)
    assert fit.r2 == pytest.approx(1.0)


def test_fit_heat_loss_needs_days_and_spread() -> None:
    assert fit_heat_loss([(10, 50)] * 6) is None
    assert fit_heat_loss([(10 + i * 0.1, 50) for i in range(10)]) is None


def test_fit_heat_loss_never_negative_base_load() -> None:
    fit = fit_heat_loss([(dt, 5 * dt - 10) for dt in (8, 10, 12, 14, 16, 18, 20)])
    assert fit is not None
    assert fit.base_kwh_per_day == 0.0


def test_fit_heat_loss_leaves_out_a_wrongly_booked_reading() -> None:
    # UA 120 W/K = 2.88 kWh per K per day, 7 kWh hot water per day
    samples = [(dt, 2.88 * dt + 7) for dt in (14, 15, 16, 17, 18, 19, 20, 21, 22, 23)]
    # the utility booked one day's heat on the next day: 11 and 103 instead of about 57 each
    samples += [(17.5, 11.0), (17.6, 103.0)]
    fit = fit_heat_loss(samples)
    assert fit is not None
    assert (fit.days, fit.rejected) == (10, 2)
    assert fit.ua == pytest.approx(120, rel=1e-6)
    assert fit.base_kwh_per_day == pytest.approx(7, rel=1e-6)


def test_fit_heat_loss_keeps_ordinary_scatter() -> None:
    noise = (1.5, -2.0, 0.5, -1.0, 2.0, -0.5, 1.0, -1.5, 0.0, 0.8)
    samples = [(dt, 2.88 * dt + 7 + error) for dt, error in zip(range(14, 24), noise)]
    fit = fit_heat_loss(samples)
    assert fit is not None
    assert fit.rejected == 0 and fit.days == 10


def _two_stage(hours: float, outdoor: float = 3.0, slow: float = 150.0, fast: float = 1.0) -> float:
    return outdoor + 19.5 * math.exp(-hours / slow) + 1.0 * math.exp(-hours / fast)


def test_cooling_curve_splits_the_fast_and_the_slow_stage() -> None:
    samples = [(step / 12, _two_stage(step / 12)) for step in range(8 * 12 + 1)]
    curve = fit_cooling_curve(samples, 3.0)
    assert curve is not None
    assert curve.fast_drop == pytest.approx(1.0, abs=0.1)
    assert curve.fast_time_constant == 1.0
    assert curve.slow_time_constant == pytest.approx(150, rel=0.1)


def test_cooling_curve_needs_enough_of_the_slow_stage() -> None:
    # the night setpoint stops the cooling after 2.5 hours: that is mostly the fast stage
    samples = [(step / 12, _two_stage(step / 12)) for step in range(int(2.5 * 12) + 1)]
    curve = fit_cooling_curve(samples, 3.0)
    assert curve is not None
    assert curve.slow_time_constant is None
    assert fit_cooling_curve(samples[:5], 3.0) is None


def test_cooling_curve_of_a_room_that_warms_up_is_rejected() -> None:
    assert fit_cooling_curve([(step / 12, 20 + step * 0.02) for step in range(30)], 3.0) is None


def test_return_tariff_is_charged_on_the_years_return() -> None:
    # penalty above 39.3 °C, 0.006562 kr per kWh per K, no bonus, weighted by energy
    tariff = ReturnTariff(annual_return=32.2, penalty_temperature=39.3, penalty_rate=0.006562)
    inputs = _inputs(return_penalty=10.0, recovery_return_rise=4.0, tariff=tariff, year_kwh=2933.0)
    recovery = 10.0  # kWh: 4 K * 10 kWh = 40 K*kWh lift the year's return by 40 / 2933 = 0.0136 K
    # 7.1 K below the penalty temperature: the recovery costs nothing
    assert return_tariff_cost(inputs, recovery) == 0.0
    # right at the penalty temperature: the whole rise, 0.006562 kr * 40 = 0.26248 kr
    at_limit = replace(inputs, tariff=replace(tariff, annual_return=39.3))
    assert return_tariff_cost(at_limit, recovery) == pytest.approx(0.26248)
    # 0.01 K below: only the 0.0036 K above it, 0.006562 kr * 0.0036 K * 2933 kWh = 0.0700 kr
    close = replace(inputs, tariff=replace(tariff, annual_return=39.29))
    assert return_tariff_cost(close, recovery) == pytest.approx(0.070017, abs=1e-5)
    # a bonus below 33 °C is lost: 0.005 kr * 40 = 0.20 kr
    bonus = replace(inputs, tariff=replace(tariff, bonus_temperature=33.0, bonus_rate=0.005))
    assert return_tariff_cost(bonus, recovery) == pytest.approx(0.20)
    # 0.2 K below the bonus temperature and only 100 kWh so far: the year's heat would cap the lift
    # below it at 0.2 K * 100 kWh = 20 K*kWh, but the whole year leaves all of it there, so the
    # whole rise loses bonus: 0.005 kr * 40 = 0.20 kr
    early = replace(inputs, tariff=replace(tariff, annual_return=32.8, bonus_temperature=33.0, bonus_rate=0.005), year_kwh=100.0)
    assert return_tariff_cost(early, recovery) == pytest.approx(0.20)
    # between the bonus and the penalty temperature nothing is lost
    between = replace(inputs, tariff=replace(tariff, annual_return=33.5, bonus_temperature=33.0, bonus_rate=0.005))
    assert return_tariff_cost(between, recovery) == 0.0
    # bonus and penalty temperature 39.3, year's return 39.2 and 100 kWh so far: the lost bonus
    # (0.20 kr) and the penalty above 39.3 (0.006562 kr * 0.3 K * 100 kWh = 0.197 kr) would count
    # the same K*kWh twice; no more than the whole rise at the higher rate, 0.006562 kr * 40
    both = replace(inputs, tariff=replace(tariff, annual_return=39.2, bonus_temperature=39.3, bonus_rate=0.005), year_kwh=100.0)
    assert return_tariff_cost(both, recovery) == pytest.approx(0.26248)


def test_a_volume_weighted_return_weighs_the_recovery_more() -> None:
    # supply 58.5 °C: the year's water cools 19.2 K, the recovery's 15.2 K, so it takes 19.2 / 15.2
    # = 1.263 times the water per kWh
    tariff = ReturnTariff(annual_return=39.3, penalty_temperature=39.3, penalty_rate=0.006562, forward_temperature=58.5)
    inputs = _inputs(recovery_return_rise=4.0, tariff=tariff, year_kwh=2933.0)
    # 0.006562 kr * 40 K*kWh * 1.263 = 0.33155 kr
    assert return_tariff_cost(inputs, 10.0) == pytest.approx(0.331554, abs=1e-5)
    # 0.01 K below the penalty temperature: (0.0172 - 0.01) K * 0.006562 kr * 2933 kWh = 0.1390 kr
    close = replace(inputs, tariff=replace(tariff, annual_return=39.29))
    assert return_tariff_cost(close, 10.0) == pytest.approx(0.139045, abs=1e-5)


def test_without_the_tariff_the_whole_rise_is_charged() -> None:
    inputs = _inputs(return_penalty=10.0, recovery_return_rise=4.0)
    # 4 K * 0.010 MWh * 10 kr per K per MWh = 0.40 kr
    assert return_tariff_cost(inputs, 10.0) == pytest.approx(0.40)
    # a tariff without this year's heat is not enough to call the recovery free: the whole rise
    # at the higher of the two rates, 0.01 kr per kWh per K * 40 K*kWh * 1.179 (supply 58.5 °C)
    tariff = ReturnTariff(annual_return=32.2, penalty_temperature=39.3, penalty_rate=0.006562, forward_temperature=58.5)
    assert return_tariff_cost(replace(inputs, tariff=tariff), 10.0) == pytest.approx(0.471749, abs=1e-5)
    assert return_tariff_cost(replace(inputs, tariff=tariff, year_kwh=0.0), 10.0) == pytest.approx(0.471749, abs=1e-5)
    # no configured rate: the tariff's own rate, 0.006562 kr * 40 * 1.179 = 0.30956 kr
    no_rate = replace(inputs, return_penalty=0.0, tariff=tariff)
    assert return_tariff_cost(no_rate, 10.0) == pytest.approx(0.309562, abs=1e-5)
    assert return_tariff_cost(replace(inputs, return_penalty=0.0), 10.0) == 0.0
    assert return_tariff_cost(inputs, 0.0) == 0.0


def test_setback_with_room_below_the_penalty_temperature_pays_no_tariff() -> None:
    tariff = ReturnTariff(annual_return=32.2, penalty_temperature=39.3, penalty_rate=0.05)
    charged = simulate_setback(_inputs(return_penalty=50.0), 2.0)
    free = simulate_setback(_inputs(return_penalty=50.0, tariff=tariff, year_kwh=3000.0), 2.0)
    assert charged.penalty_cost > 0
    assert free.penalty_cost == 0.0
    assert free.saving_kwh == charged.saving_kwh


def test_cooling_time_constant_matches_newton_cooling() -> None:
    tau = 50.0
    end = 0 + (21 - 0) * math.exp(-4 / tau)
    assert cooling_time_constant(21, end, 0, 4) == pytest.approx(tau)
    assert cooling_time_constant(21, 21.2, 0, 4) is None


def test_supply_advice_lowers_when_valves_are_mostly_closed() -> None:
    advice = advise_supply(50, [RoomDemand("Living", 20), RoomDemand("Office", 25)], 20, 80)
    assert advice is not None
    assert (advice.action, advice.target, advice.reason, advice.key_room) == ("lower", 48, "valves_mostly_closed", "Office")


def test_supply_advice_raises_for_a_starved_room_and_ignores_excluded() -> None:
    rooms = [RoomDemand("Living", 100, cold_minutes=45), RoomDemand("Bath", 100, cold_minutes=90, exclude=True)]
    advice = advise_supply(40, rooms, 20, 80)
    assert advice is not None
    assert (advice.action, advice.delta, advice.reason) == ("raise", 1.0, "rooms_starved")


def test_supply_advice_holds_in_band_and_at_limit() -> None:
    assert advise_supply(45, [RoomDemand("Living", 75)], 20, 80).action == "hold"  # type: ignore[union-attr]
    at_limit = advise_supply(20, [RoomDemand("Living", 10)], 20, 80)
    assert at_limit is not None
    assert (at_limit.action, at_limit.reason) == ("hold", "at_limit")
    assert advise_supply(None, [RoomDemand("Living", 10)], 20, 80) is None


def test_return_limit_raised_only_when_the_limiter_starves_a_room() -> None:
    starved = [RoomDemand("Living", 100, cold_minutes=45)]
    # return at the limit: the limiter holds the flow back
    advice = advise_return_limit(35, 34.5, starved, 30, 20, 60)
    assert advice is not None and (advice.action, advice.target, advice.reason) == ("raise", 36, "return_starved")
    # return well below the limit: a higher limit would not help
    advice = advise_return_limit(35, 28, starved, 30, 20, 60)
    assert advice is not None and (advice.action, advice.reason) == ("hold", "starved_not_limited")


def test_return_limit_lowered_towards_the_target() -> None:
    rooms = [RoomDemand("Living", 60)]
    advice = advise_return_limit(40, 38, rooms, 35, 20, 60)
    assert advice is not None and (advice.action, advice.target, advice.reason) == ("lower", 39, "above_target")
    advice = advise_return_limit(35, 33, rooms, 35, 20, 60)
    assert advice is not None and (advice.action, advice.reason) == ("hold", "at_target")
    advice = advise_return_limit(20, 19, rooms, 15, 20, 60)
    assert advice is not None and (advice.action, advice.reason) == ("hold", "at_limit")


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


def test_the_house_cools_in_two_stages() -> None:
    single = _inputs(ua=200.0, time_constant=40.0)
    # no fast drop and the slow time constant the single one: the same house
    same = replace(single, fast_drop=0.0, fast_time_constant=1.0, slow_time_constant=40.0)
    assert simulate_setback(same, 3.0).lowest_temperature == simulate_setback(single, 3.0).lowest_temperature
    assert simulate_setback(same, 3.0).saving_kwh == pytest.approx(simulate_setback(single, 3.0).saving_kwh, abs=0.002)
    # 1 K within about an hour, then the walls with 200 h: at the start of heating (4.5 h at 3 K) the
    # room is 20 e^(-4.5/200) + e^(-4.5) = 19.57 + 0.01 above outdoor
    two = replace(single, fast_drop=1.0, fast_time_constant=1.0, slow_time_constant=200.0)
    assert recovery_offset(8.0, 3.0, 1.0) == 4.5
    deep = simulate_setback(two, 3.0)
    assert deep.lowest_temperature == pytest.approx(20 * math.exp(-4.5 / 200) + math.exp(-4.5), abs=0.01)
    # faster at first than one time constant of 40 h (more degree hours), slower later
    assert (simulate_setback(two, 0.5).kelvin_hours, simulate_setback(single, 0.5).kelvin_hours) == (3.49, 3.38)
    assert deep.lowest_temperature > simulate_setback(single, 3.0).lowest_temperature
    # the fast stage is the air at the thermostats, not the walls: only the slow stage saves heat
    assert (deep.kelvin_hours, deep.saving_kwh) == (5.54, 0.309)
    assert deep.saving_kwh < two.ua * deep.kelvin_hours / 1000
    assert simulate_setback(two, 0.5).saving_kwh < simulate_setback(single, 0.5).saving_kwh
    # a fast drop larger than the house is above outdoor: all of it fast, nothing saved
    huge = simulate_setback(replace(two, fast_drop=25.0), 3.0)
    assert (huge.lowest_temperature, huge.saving_kwh) == (18.0, 0.0)
    # the night setpoint holds the room: 1 K
    assert simulate_setback(two, 1.0).lowest_temperature == 20.0
    # with a dead time heating starts earlier and the room waits at its lowest: still only the slow stage saves
    late = simulate_setback(replace(two, dead_time=0.5), 3.0)
    assert (late.lowest_temperature, late.kelvin_hours, late.saving_kwh) == (19.6, 5.77, 0.316)
    assert late.saving_kwh < two.ua * late.kelvin_hours / 1000
    # a missing stage is the single time constant
    assert simulate_setback(replace(two, slow_time_constant=None), 3.0) == simulate_setback(single, 3.0)


def test_the_two_stages_never_take_the_stored_heat_lower() -> None:
    # the return tariff on the stored heat: the larger of UA * tau * drop and the two stages' own
    # 3 K of return rise at 0.1 per K*kWh: 0.3 per kWh of recovery
    charged = _inputs(return_penalty=100.0)
    walls = replace(charged, fast_drop=1.0, fast_time_constant=1.0, slow_time_constant=60.0)
    option = simulate_setback(walls, 3.0)
    # 60 h walls: 18.57 °C, 2.5 h recovering. UA * 40 h * 2.43 K = 19.44 kWh against
    # UA * (60 h * 1.45 K + 1 h * 0.99 K) = 17.5 kWh: the single model's, plus 2.5 h * 4.2 kW
    assert (option.lowest_temperature, option.recovery_hours) == (18.57, 2.5)
    assert option.penalty_cost == pytest.approx(0.3 * (19.44 + 10.5), abs=0.02)
    heavy = simulate_setback(replace(walls, slow_time_constant=2000.0), 3.0)
    # 2000 h walls: 19.97 °C, the slow stage 0.045 K down holds 2000 h * 200 W/K * 0.045 K = 18 kWh,
    # far more than UA * 40 h * 1.03 K = 8.2 kWh: the two stages' (with 1.1 h * 4.2 kW)
    assert heavy.lowest_temperature == 19.97
    assert heavy.penalty_cost > 0.3 * (8.24 + 1.1 * 4.2) + 1.0


def test_setback_saves_and_is_back_at_comfort_in_time() -> None:
    option = simulate_setback(_inputs(), 2.0)
    assert option.lowest_temperature >= 19.0
    assert option.saving_kwh > 0
    assert option.recovery_hours > 0
    assert option.penalty_cost == 0.0


def test_heating_starts_at_the_published_time() -> None:
    # 8 h night, 2 K at 1 K/h: heating starts after 5.5 h, as if the house cooled the whole 2 K
    assert recovery_offset(8.0, 2.0, 1.0) == 5.5
    assert recovery_offset(8.0, 9.0, 1.0) == 0.0
    assert recovery_offset(8.0, 0.0, 1.0) is None
    option = simulate_setback(_inputs(), 2.0)
    assert option.lowest_temperature == 19.0  # 21 °C cools past 19 °C within 5.5 h (tau 40 h)
    assert option.recovery_hours == pytest.approx(2.0, abs=0.11)
    # a slowly cooling house is warm again long before the night ends: heating only while it is cold
    heavy = simulate_setback(_inputs(time_constant=300), 2.0)
    assert heavy.recovery_hours < 0.6
    # the saving is no more than the depth held until heating starts
    assert option.saving_kwh <= 200 * 2.0 * 5.5 / 1000


def test_a_setback_that_cannot_be_recovered_is_no_option() -> None:
    # 8 h night at 0.4 K/h: 3 K needs 7.5 h of heating plus the margin
    _, options = plan_setback(_inputs(heat_up_rate=0.4), max_setback=4, min_saving=0.0)
    assert [option.depth for option in options] == [0.5, 1.0, 1.5, 2.0, 2.5]


def test_heavy_house_barely_saves() -> None:
    light = simulate_setback(_inputs(time_constant=20), 3.0)
    heavy = simulate_setback(_inputs(time_constant=300), 3.0)
    assert heavy.saving_kwh < light.saving_kwh / 3


def test_return_tariff_makes_setback_not_worth_it() -> None:
    best, options = plan_setback(_inputs(), max_setback=4, min_saving=0.5)
    assert best is not None and best.net >= 0.5
    assert len(options) == 8
    expensive, _ = plan_setback(_inputs(return_penalty=5000), max_setback=4, min_saving=0.5)
    assert expensive is None


def test_no_setback_when_it_is_warm_outside() -> None:
    assert plan_setback(_inputs(outdoor=21), 4, 0.5) == (None, [])


def test_setback_respects_the_lowest_room_temperature() -> None:
    option = simulate_setback(_inputs(time_constant=10, hours=12, min_room_temperature=19), 6.0)
    assert option.lowest_temperature >= 19.0


def test_night_window_over_midnight() -> None:
    start, end = time(22), time(6)
    window = next_window(datetime(2026, 11, 2, 3, 0, tzinfo=TZ), start, end)
    assert window == (datetime(2026, 11, 1, 22, tzinfo=TZ), datetime(2026, 11, 2, 6, tzinfo=TZ))
    window = next_window(datetime(2026, 11, 2, 12, 0, tzinfo=TZ), start, end)
    assert window == (datetime(2026, 11, 2, 22, tzinfo=TZ), datetime(2026, 11, 3, 6, tzinfo=TZ))
    assert in_window(datetime(2026, 11, 2, 23, 0, tzinfo=TZ), start, end)
    assert not in_window(datetime(2026, 11, 2, 7, 0, tzinfo=TZ), start, end)


def _hours(first: datetime, temperatures: list[float]) -> list[tuple[datetime, float]]:
    return [(first + timedelta(hours=index), value) for index, value in enumerate(temperatures)]


def test_forecast_mean_over_the_night():
    tz = ZoneInfo("Europe/Copenhagen")
    start, end = datetime(2026, 1, 10, 21, tzinfo=tz), datetime(2026, 1, 11, 7, tzinfo=tz)
    # hourly from 18:00: only the hours from 21:00 to 07:00 count
    forecast = _hours(datetime(2026, 1, 10, 18, tzinfo=tz), [10.0] * 3 + [-2.0] * 5 + [-6.0] * 5 + [10.0] * 3)
    assert forecast_mean(forecast, start, end) == pytest.approx(-4.0)
    # an hour that overlaps the span by half counts half
    assert forecast_mean(forecast, start - timedelta(minutes=30), end) == pytest.approx((5.0 - 2.0 * 5 - 6.0 * 5) / 10.5)


def test_a_forecast_that_covers_too_little_of_the_night_is_not_used():
    tz = ZoneInfo("Europe/Copenhagen")
    start, end = datetime(2026, 1, 10, 21, tzinfo=tz), datetime(2026, 1, 11, 7, tzinfo=tz)
    # 7 of 10 hours: below three quarters
    assert forecast_mean(_hours(start, [-3.0] * 7), start, end) is None
    assert forecast_mean(_hours(start, [-3.0] * 8), start, end) == pytest.approx(-3.0)
    assert forecast_mean([], start, end) is None
    assert forecast_mean(_hours(start, [-3.0] * 10), end, start) is None


def test_a_forecast_value_that_is_no_temperature_is_left_out():
    tz = ZoneInfo("Europe/Copenhagen")
    start, end = datetime(2026, 1, 10, 21, tzinfo=tz), datetime(2026, 1, 11, 7, tzinfo=tz)
    values = [-3.0] * 10
    values[4] = 999.0
    assert forecast_mean(_hours(start, values), start, end) == pytest.approx(-3.0)
    values[5:8] = [-999.0] * 3  # four of ten hours left out: too little is left
    assert forecast_mean(_hours(start, values), start, end) is None


def test_forecast_coverage_is_counted_in_real_time():
    # the clock goes forward in the night: 21:00 to 07:00 is nine real hours
    tz = ZoneInfo("Europe/Copenhagen")
    start, end = datetime(2026, 3, 28, 21, tzinfo=tz), datetime(2026, 3, 29, 7, tzinfo=tz)
    first = start.astimezone(ZoneInfo("UTC"))
    # seven real hours from the start: 7/9 of the night (by the wall clock it would be 7/10)
    assert forecast_mean(_hours(first, [-3.0] * 7), start, end) == pytest.approx(-3.0)
    assert forecast_mean(_hours(first, [-3.0] * 6), start, end) is None


def test_forecast_at_now():
    tz = ZoneInfo("Europe/Copenhagen")
    forecast = _hours(datetime(2026, 1, 10, 20, tzinfo=tz), [1.0, 2.0, 999.0])
    assert forecast_at(forecast, datetime(2026, 1, 10, 20, 5, tzinfo=tz)) == 1.0
    # a forecast that starts at the next full hour
    assert forecast_at(forecast, datetime(2026, 1, 10, 19, 30, tzinfo=tz)) == 1.0
    assert forecast_at(forecast, datetime(2026, 1, 10, 18, 30, tzinfo=tz)) is None
    # a value that is no temperature is no value now
    assert forecast_at(forecast, datetime(2026, 1, 10, 22, 30, tzinfo=tz)) is None


def test_night_outdoor_is_the_forecasts_change_from_the_outdoor_value_now():
    tz = ZoneInfo("Europe/Copenhagen")
    start, end = datetime(2026, 1, 10, 21, tzinfo=tz), datetime(2026, 1, 11, 7, tzinfo=tz)
    now = datetime(2026, 1, 10, 20, 5, tzinfo=tz)
    forecast = _hours(datetime(2026, 1, 10, 20, tzinfo=tz), [-1.0] + [-6.0] * 10)
    # the sensor reads 2 K above the forecast now: the night is 5 K colder than the sensor now
    assert night_outdoor(forecast, start, end, now, 1.0) == pytest.approx(-4.0)
    # in the night: only what is left of it
    late = datetime(2026, 1, 11, 2, 30, tzinfo=tz)
    assert night_outdoor(forecast, start, end, late, -5.0) == pytest.approx(-5.0)
    assert night_outdoor(forecast, start, end, now, None) is None
    # a forecast that does not hold now (it starts later) or does not cover the night
    assert night_outdoor(forecast[3:], start, end, now, 1.0) is None
    assert night_outdoor(forecast[:4], start, end, now, 1.0) is None
