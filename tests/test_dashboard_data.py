"""The data the dashboard reads as attributes: the nights (night_setback), the energy check's days
and the heat per degree day (heat_loss_coefficient)."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.degree_dealer.sensor import ENERGY_DAYS_SHOWN, NIGHTS_SHOWN, _night_row

from .test_model_check import _days
from .test_night_plan import SETBACK, _at, _refresh, _setup
from .test_nights import _run

HEAT_LOSS = "sensor.degree_dealer_heat_loss_coefficient"


def _finished(index: int, total: int) -> dict:
    """A finished night (nights.finish_night) dated index days after the first of `total` nights."""
    record = _run(2.0, 8.0, 9.0)
    start = datetime(2026, 1, 10, 21, 0, tzinfo=dt_util.get_default_time_zone()) + timedelta(days=index - total)
    return {**record, "start": start.isoformat(), "end": (start + timedelta(hours=10)).isoformat(), "date": start.date().isoformat()}


async def test_night_setback_lists_the_last_14_nights_newest_first(hass: HomeAssistant, entry, freezer) -> None:
    await _setup(hass, entry, freezer, _at(10, 12))
    coordinator = entry.runtime_data
    coordinator.learner.nights = [_finished(index, 20) for index in range(20)]
    await _refresh(hass, entry, freezer, _at(10, 12, 5))

    rows = hass.states.get(SETBACK).attributes["nights"]
    assert len(rows) == NIGHTS_SHOWN == 14
    dates = [row["date"] for row in rows]
    # the newest night is the last one kept; the six oldest are left out
    assert dates == sorted(dates, reverse=True)
    assert dates[0] == coordinator.learner.nights[-1]["date"]
    assert dates[-1] == coordinator.learner.nights[-NIGHTS_SHOWN]["date"]
    row = rows[0]
    assert row["depth"] == 2.0
    assert row["lowest"] == pytest.approx(coordinator.learner.nights[-1]["lowest"])
    assert row["comfort_reached"] is True and row["valid"] is True and row["invalid"] is None
    assert datetime.fromisoformat(row["start"]).utcoffset() is not None  # an ISO time with its offset


async def test_nights_are_empty_before_any_night_and_missing_values_stay_none(hass: HomeAssistant, entry, freezer) -> None:
    await _setup(hass, entry, freezer, _at(10, 12))
    assert hass.states.get(SETBACK).attributes["nights"] == []

    # a record stored by an older version: its missing fields are None, never 0 or a favourable value
    row = _night_row({"date": "2026-01-01", "depth": 1.5, "valid": False, "reason": "missing"})
    assert row == {
        "date": "2026-01-01",
        "start": None,
        "end": None,
        "depth": 1.5,
        "planned": None,
        "mode": None,
        "lowest": None,
        "outdoor": None,
        "recovery_start": None,
        "comfort_at": None,
        "comfort_reached": None,
        "return_rise": None,
        "valid": False,
        "invalid": "missing",
    }
    assert _night_row({})["comfort_reached"] is None and _night_row({})["valid"] is None


def test_night_row_takes_the_planned_depth_from_the_prediction() -> None:
    record = _run(2.0, 8.0, 9.0)
    assert _night_row(record)["planned"] is None  # no plan was made for the test record
    assert _night_row({**record, "predicted": {"depth": 2.5}})["planned"] == 2.5
    assert _night_row({**record, "plan": "advice"})["mode"] == "advice"


async def test_energy_days_are_the_days_of_the_check_oldest_first(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    await _setup(hass, entry, freezer, _at(10, 12))
    coordinator = entry.runtime_data
    days = _days(40)
    monkeypatch.setattr(coordinator.learner, "heat_loss_days", lambda lag=0: list(days))
    await _refresh(hass, entry, freezer, _at(10, 12, 10))

    attributes = hass.states.get(HEAT_LOSS).attributes
    rows = attributes["energy_days"]
    # the check predicts the last 30 of the 40 days, each from the days before it
    assert len(rows) == ENERGY_DAYS_SHOWN == 30
    assert rows[0]["date"] == days[10][0].isoformat() and rows[-1]["date"] == days[-1][0].isoformat()
    assert [row["date"] for row in rows] == sorted(row["date"] for row in rows)
    assert set(rows[0]) == {"date", "measured", "predicted"}
    assert rows[0]["measured"] == round(days[10][2], 1)
    # the fit is exact here, so the prediction matches the meter
    assert rows[0]["predicted"] == pytest.approx(rows[0]["measured"], abs=0.1)
    # the summary of the check stays as it was, without the per-day lists
    assert attributes["energy_check"]["days"] == 30
    assert "daily" not in attributes["energy_check"] and "sun_daily" not in attributes["energy_check"]
    # heat per degree day of the coefficient in use: ua * 24 / 1000 (150 W/K -> 3.6 kWh per K·day)
    assert attributes["kwh_per_degree_day"] == pytest.approx(3.6, abs=0.02)


async def test_energy_days_and_heat_per_degree_day_are_none_without_data(hass: HomeAssistant, entry, freezer) -> None:
    await _setup(hass, entry, freezer, _at(10, 12))
    attributes = hass.states.get(HEAT_LOSS).attributes
    assert attributes["energy_check"] is None
    assert attributes["energy_days"] is None
    assert attributes["kwh_per_degree_day"] is None


def test_energy_days_follow_the_sun_fit_once_it_is_in_use() -> None:
    from custom_components.degree_dealer.coordinator import DegreeDealerData
    from custom_components.degree_dealer.sensor import _energy_days

    plain = [{"date": "2026-01-01", "measured": 10.0, "predicted": 9.5}]
    sun = [{"date": "2026-01-01", "measured": 10.0, "predicted": 10.2}]
    check = {"days": 1, "daily": plain, "sun": {"days": 1}, "sun_daily": sun}
    assert _energy_days(DegreeDealerData(energy_check=check, sun_in_use=False)) == plain
    assert _energy_days(DegreeDealerData(energy_check=check, sun_in_use=True)) == sun
    # no check: None, not an empty list that would read as a day without heat loss
    assert _energy_days(DegreeDealerData(energy_check=None)) is None
    assert _energy_days(DegreeDealerData(energy_check={"days": 1, "daily": None, "sun_daily": None})) is None
