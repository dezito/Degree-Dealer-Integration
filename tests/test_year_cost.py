"""The year's cost, its projection and the aconto settlement (return_excess), and the return by month."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from custom_components.degree_dealer.const import (
    CONF_ACONTO_PER_MONTH,
    CONF_FIXED_CHARGES_PER_YEAR,
    CONF_HEAT_PRICE,
    ECONOMY_KEYS,
    default_options,
)
from custom_components.degree_dealer.coordinator import DegreeDealerCoordinator, DegreeDealerData
from custom_components.degree_dealer.model import (
    RETURN_MONTHS,
    HeatLossFit,
    ReturnTariff,
    predict_day,
    project_year_kwh,
    return_by_month,
    tariff_charge,
)

TZ = ZoneInfo("Europe/Copenhagen")
# a house that loses 200 W/K and needs 5 kWh a day for hot water: 21 °C indoors and 0 °C outdoors
# is 105.8 kWh a day
FIT = HeatLossFit(ua=200.0, base_kwh_per_day=5.0, days=10, r2=0.9)
DAY_AT_ZERO = 200.0 * 24 / 1000 * 21 + 5.0
TARIFF = ReturnTariff(annual_return=40.0, penalty_temperature=39.3, penalty_rate=0.01)


# -- model ----------------------------------------------------------------------------------------


def test_tariff_charge_is_the_penalty_above_the_penalty_temperature() -> None:
    # 0.7 K above 39.3 °C at 0.01 money per K per kWh over 1000 kWh
    assert tariff_charge(TARIFF, 1000.0) == pytest.approx(7.0)
    # right at the penalty temperature and below it nothing is charged
    assert tariff_charge(TARIFF, 1000.0) > 0
    assert tariff_charge(ReturnTariff(annual_return=39.3, penalty_temperature=39.3, penalty_rate=0.01), 1000.0) == 0.0
    assert tariff_charge(ReturnTariff(annual_return=35.0, penalty_temperature=39.3, penalty_rate=0.01), 1000.0) == 0.0


def test_tariff_charge_minus_the_bonus_below_the_bonus_temperature() -> None:
    bonus = ReturnTariff(annual_return=32.0, penalty_temperature=39.3, penalty_rate=0.01, bonus_temperature=33.0, bonus_rate=0.005)
    # 1 K below the bonus temperature at 0.005 per K per kWh: a bonus, a negative charge
    assert tariff_charge(bonus, 1000.0) == pytest.approx(-5.0)
    # above the bonus temperature no bonus is paid and below the penalty nothing is charged
    assert tariff_charge(ReturnTariff(40.0, 39.3, 0.01, 33.0, 0.005), 1000.0) == pytest.approx(7.0)


def test_predict_day_uses_the_fit_below_the_cutoff_and_the_base_load_from_it() -> None:
    assert predict_day(FIT, 0.0, 21.0) == pytest.approx(DAY_AT_ZERO)
    # 12 °C and warmer: the base load only (the fit leaves such days out)
    assert predict_day(FIT, 12.0, 21.0) == pytest.approx(5.0)
    assert predict_day(FIT, 15.0, 21.0) == pytest.approx(5.0)


def test_predict_day_takes_the_sun_off_with_a_fit_with_the_sun() -> None:
    with_sun = HeatLossFit(ua=200.0, base_kwh_per_day=5.0, days=20, r2=0.9, sun_area=10.0)
    # 0.5 kWh/m² of sun gives 10 * 0.5 = 5 kWh
    assert predict_day(with_sun, 0.0, 21.0, 0.5) == pytest.approx(DAY_AT_ZERO - 5.0)


def test_projection_adds_the_predicted_days_to_the_heat_so_far() -> None:
    rest = [(0.0, 21.0, None), (0.0, 21.0, None), (15.0, 21.0, None)]
    assert project_year_kwh(1000.0, rest, FIT) == pytest.approx(1000.0 + 2 * DAY_AT_ZERO + 5.0)
    assert project_year_kwh(1000.0, [], FIT) == 1000.0


def test_projection_fills_the_days_without_last_years_values_with_their_mean() -> None:
    rest = [(0.0, 21.0, None)] * 9 + [(None, 21.0, None)]
    # 9 of 10 days have values (90 % is enough): the tenth is the mean of the nine
    assert project_year_kwh(1000.0, rest, FIT) == pytest.approx(1000.0 + 10 * DAY_AT_ZERO)


def test_projection_needs_ninety_percent_of_the_days() -> None:
    rest = [(0.0, 21.0, None)] * 8 + [(None, 21.0, None)] * 2
    assert project_year_kwh(1000.0, rest, FIT) is None
    # a day without an indoor mean counts as missing too
    assert project_year_kwh(1000.0, [(0.0, None, None)] * 10, FIT) is None


def test_projection_with_the_sun_needs_the_sun_of_the_days() -> None:
    with_sun = HeatLossFit(ua=200.0, base_kwh_per_day=5.0, days=20, r2=0.9, sun_area=10.0)
    assert project_year_kwh(1000.0, [(0.0, 21.0, None)] * 10, with_sun) is None
    assert project_year_kwh(1000.0, [(0.0, 21.0, 0.0)] * 10, with_sun) == pytest.approx(1000.0 + 10 * DAY_AT_ZERO)


def test_return_by_month_weights_the_day_means_by_kwh() -> None:
    days = [
        (date(2025, 12, 31), 30.0, 50.0),
        (date(2026, 1, 10), 30.0, 100.0),
        (date(2026, 1, 11), 32.0, 300.0),
        (date(2026, 2, 1), 36.0, 200.0),
        (date(2026, 2, 3), 36.0, 100.0),
        (date(2026, 2, 2), 40.0, 0.0),  # no kWh: not counted
        (date(2026, 3, 5), 40.0, 0.0),  # a month without a counted day is left out
    ]
    months = return_by_month(days)
    assert [row["month"] for row in months] == ["2025-12", "2026-01", "2026-02"]
    january = months[1]
    assert january == {"month": "2026-01", "return": 31.5, "year_return": 31.5, "kwh": 400}
    february = months[2]
    # the month's own return; year to date from 1 January (the 2025 days are not in 2026)
    assert february["return"] == 36.0
    assert february["year_return"] == pytest.approx(round((30 * 100 + 32 * 300 + 36 * 300) / 700, 1))
    assert february["kwh"] == 300
    assert months[0]["year_return"] == 30.0


def test_return_by_month_keeps_the_last_two_years_of_months() -> None:
    days = [(date(2024, 1, 1) + timedelta(days=31 * index), 35.0, 10.0) for index in range(40)]
    months = return_by_month(days)
    assert len(months) == RETURN_MONTHS == 24
    assert months == return_by_month(days, 24)
    assert months[-1]["month"] == sorted({f"{day.year}-{day.month:02d}" for day, _, _ in days})[-1]


# -- coordinator: _year_costs (the real methods, bound to a stand-in for the coordinator) ---------


def _costs(options: dict, data: DegreeDealerData, days: list[dict], now: datetime) -> DegreeDealerData:
    fake = SimpleNamespace(options=options, learner=SimpleNamespace(days=days))
    fake._projection_fit = partial(DegreeDealerCoordinator._projection_fit, fake)
    fake._rest_of_year = partial(DegreeDealerCoordinator._rest_of_year, fake)
    DegreeDealerCoordinator._year_costs(fake, data, now)
    return data


def _last_year_days(until: date = date(2025, 12, 31), outdoor: float | None = 0.0, indoor: float | None = 21.0) -> list[dict]:
    days = []
    day = date(2025, 1, 1)
    while day <= until:
        days.append({"date": day.isoformat(), "outdoor": outdoor, "indoor": indoor, "return": 35.0})
        day += timedelta(days=1)
    return days


def _options(**overrides: float) -> dict:
    return {**default_options(), CONF_HEAT_PRICE: 1.0, **overrides}


def _data(**overrides: object) -> DegreeDealerData:
    # the meter's newest day is today (no lag): the projection predicts the days after it
    data = DegreeDealerData(year_kwh=1000.0, year_kwh_until="2026-03-15", tariff=TARIFF, ua=200.0, ua_source="learnt", heat_loss=FIT)
    for key, value in overrides.items():
        setattr(data, key, value)
    return data


MARCH = datetime(2026, 3, 15, 12, 0, tzinfo=TZ)
# the days left in 2026 after 15 March
REST_DAYS = (date(2026, 12, 31) - date(2026, 3, 15)).days


def test_year_costs_and_settlement_with_an_aconto() -> None:
    options = _options(**{CONF_ACONTO_PER_MONTH: 300.0, CONF_FIXED_CHARGES_PER_YEAR: 1200.0})
    data = _costs(options, _data(), _last_year_days(), MARCH)
    assert data.year_heat_cost == 1000.0
    assert data.year_tariff_cost == pytest.approx(7.0)
    # 291 days left of 105.8 kWh: 31787.8 kWh
    assert REST_DAYS == 291
    assert data.year_projected_kwh == 31788
    # 31787.8 kWh at 1.0, the tariff's 0.7 K x 0.01 over them (222.51) and the fixed charges of 1200
    assert data.year_projected_cost == 33210.31
    # three months begun (March) at 300 a month; the year's aconto of 3600 is far below: to pay
    assert data.aconto_paid == 900.0
    assert data.aconto_year == 3600.0
    assert data.settlement == -29610.31


def test_the_days_the_meter_lags_are_projected_too() -> None:
    # the newest meter day is three days ago: those days and today are predicted, not left out
    data = _costs(_options(), _data(year_kwh_until="2026-03-12"), _last_year_days(), MARCH)
    assert data.year_projected_kwh == round(1000.0 + (REST_DAYS + 3) * DAY_AT_ZERO)


def test_no_settlement_without_the_fixed_charges() -> None:
    # the aconto covers the subscription and power charges too: without them the settlement would look too good
    data = _costs(_options(**{CONF_ACONTO_PER_MONTH: 300.0}), _data(), _last_year_days(), MARCH)
    assert data.aconto_paid == 900.0 and data.year_projected_cost is not None
    assert data.settlement is None


def test_no_aconto_means_no_aconto_or_settlement() -> None:
    data = _costs(_options(), _data(), _last_year_days(), MARCH)
    assert data.aconto_paid is None and data.aconto_year is None and data.settlement is None
    assert data.year_projected_cost is not None


def test_without_a_usable_tariff_the_projected_cost_is_none() -> None:
    options = _options(**{CONF_ACONTO_PER_MONTH: 300.0, CONF_FIXED_CHARGES_PER_YEAR: 1200.0})
    # a stale or missing tariff (data.tariff None): no tariff charge, so no projected cost
    data = _costs(options, _data(tariff=None), _last_year_days(), MARCH)
    assert data.year_tariff_cost is None
    assert data.year_projected_kwh is not None
    assert data.year_projected_cost is None
    assert data.settlement is None
    assert data.aconto_paid == 900.0


def test_too_little_last_year_data_gives_no_projection() -> None:
    data = _costs(_options(**{CONF_ACONTO_PER_MONTH: 300.0}), _data(), _last_year_days(until=date(2025, 6, 1)), MARCH)
    assert data.year_projected_kwh is None
    assert data.year_projected_cost is None
    assert data.settlement is None
    # the cost so far does not need the projection
    assert data.year_heat_cost == 1000.0


def test_no_heat_loss_fit_gives_no_projection() -> None:
    data = _costs(_options(), _data(ua=None, ua_source=None, heat_loss=None), _last_year_days(), MARCH)
    assert data.year_projected_kwh is None and data.year_projected_cost is None


def test_manual_coefficient_projects_with_the_learnt_base_load() -> None:
    data = _costs(_options(), _data(ua=100.0, ua_source="manual"), _last_year_days(), MARCH)
    day = 100.0 * 24 / 1000 * 21 + 5.0
    assert data.year_projected_kwh == round(1000.0 + REST_DAYS * day)


def test_no_year_heat_gives_no_cost_so_far() -> None:
    data = _costs(_options(), _data(year_kwh=None, tariff=None), _last_year_days(), MARCH)
    assert data.year_heat_cost is None and data.year_tariff_cost is None and data.year_projected_kwh is None


def test_the_sun_of_another_source_is_not_used_for_the_projection() -> None:
    sun_fit = HeatLossFit(ua=200.0, base_kwh_per_day=5.0, days=20, r2=0.9, sun_area=10.0)
    days = [{**day, "sun": 0.0, "sun_source": "sensor:sun.other"} for day in _last_year_days()]
    data = _costs(_options(), _data(ua_source="learnt_sun", heat_loss_sun=sun_fit), days, MARCH)
    assert data.year_projected_kwh is None
    # the same days from the source of the fit are used
    days = [{**day, "sun": 0.0, "sun_source": "cloud"} for day in _last_year_days()]
    data = _costs(_options(), _data(ua_source="learnt_sun", heat_loss_sun=sun_fit), days, MARCH)
    assert data.year_projected_kwh == round(1000.0 + REST_DAYS * DAY_AT_ZERO)


def test_the_projection_is_for_the_calendar_year_and_leap_days_use_28_february() -> None:
    now = datetime(2028, 2, 28, 12, 0, tzinfo=TZ)
    days = [{**day, "date": day["date"].replace("2025", "2027")} for day in _last_year_days()]
    # only 28 February 2027 was cold (-10 °C): 29 February 2028 must be predicted from it
    for day in days:
        if day["date"] == "2027-02-28":
            day["outdoor"] = -10.0
    data = _costs(_options(), _data(year_kwh_until="2028-02-28"), days, now)
    # 2028 is a leap year: the 307 days left are 29 February to 31 December; 29 February at 31 K
    # difference (153.8 kWh), the other 306 at 21 K (105.8 kWh)
    assert data.year_projected_kwh == round(1000.0 + 153.8 + 306 * DAY_AT_ZERO) == 33529


def test_the_sun_is_not_needed_on_days_the_fit_does_not_use() -> None:
    sun_fit = HeatLossFit(ua=200.0, base_kwh_per_day=5.0, days=20, r2=0.9, sun_area=10.0)
    # warm days (the base load only) without a sun value count; a cold day without one does not
    rest = [(15.0, 21.0, None)] * 9 + [(0.0, 21.0, 0.0)]
    assert project_year_kwh(0.0, rest, sun_fit) == pytest.approx(9 * 5.0 + DAY_AT_ZERO)
    assert project_year_kwh(0.0, [(0.0, 21.0, None)] * 2 + [(0.0, 21.0, 0.0)] * 8, sun_fit) is None


def test_options_default_for_entries_saved_before_them() -> None:
    old_entry = {CONF_HEAT_PRICE: 0.9}
    options = {**default_options(), **old_entry}
    assert options[CONF_ACONTO_PER_MONTH] == 0.0
    assert options[CONF_FIXED_CHARGES_PER_YEAR] == 0.0
    assert CONF_ACONTO_PER_MONTH in ECONOMY_KEYS and CONF_FIXED_CHARGES_PER_YEAR in ECONOMY_KEYS
