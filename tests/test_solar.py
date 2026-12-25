"""The sun in the heat loss fit: sunshine from the sun's elevation and the cloud cover."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from homeassistant.core import HomeAssistant

from custom_components.degree_dealer.const import CONF_MANUAL_UA, CONF_WEATHER
from custom_components.degree_dealer.learning import HouseLearner
from custom_components.degree_dealer.model import energy_check, fit_heat_loss, fit_heat_loss_sun
from custom_components.degree_dealer.solar import clear_sky_irradiance, irradiance, sun_elevation

from .test_night_plan import _at, _refresh, _setup

TZ = ZoneInfo("Europe/Copenhagen")
COPENHAGEN = (55.68, 12.57)


def test_the_sun_stands_where_it_should() -> None:
    # solar noon in Copenhagen (12:57 local winter time, 13:10 in June): 90° - latitude ± the tilt of the earth
    assert sun_elevation(datetime(2026, 6, 21, 13, 10, tzinfo=TZ), *COPENHAGEN) == pytest.approx(57.8, abs=0.5)
    assert sun_elevation(datetime(2026, 12, 21, 12, 7, tzinfo=TZ), *COPENHAGEN) == pytest.approx(10.9, abs=0.5)
    assert sun_elevation(datetime(2026, 12, 21, 0, 0, tzinfo=TZ), *COPENHAGEN) < -50
    # the same moment in another time zone is the same sun
    moment = datetime(2026, 3, 20, 10, 0, tzinfo=TZ)
    assert sun_elevation(moment, *COPENHAGEN) == sun_elevation(moment.astimezone(ZoneInfo("UTC")), *COPENHAGEN)


def test_clouds_take_the_sun_away() -> None:
    assert clear_sky_irradiance(-5.0) == 0.0
    assert clear_sky_irradiance(90.0) == pytest.approx(1037, abs=2)
    noon = datetime(2026, 6, 21, 13, 10, tzinfo=TZ)
    clear = irradiance(noon, *COPENHAGEN, 0.0)
    assert clear == pytest.approx(clear_sky_irradiance(sun_elevation(noon, *COPENHAGEN)))
    assert irradiance(noon, *COPENHAGEN, 100.0) == pytest.approx(clear * 0.25)
    assert irradiance(noon, *COPENHAGEN, 50.0) == pytest.approx(clear * (1 - 0.75 * 0.5**3.4))
    assert irradiance(datetime(2026, 6, 21, 1, 0, tzinfo=TZ), *COPENHAGEN, 0.0) == 0.0
    # without a cloud cover there is no sun at all, also at night: the day must have it all day
    assert irradiance(noon, *COPENHAGEN, None) is None
    assert irradiance(noon, *COPENHAGEN, float("nan")) is None
    assert irradiance(noon, *COPENHAGEN, 140.0) == irradiance(noon, *COPENHAGEN, 100.0)


def _sun_days(count: int, *, ua: float = 150.0, base: float = 10.0, area: float = 6.0) -> list[tuple[date, float, float, float]]:
    """The colder days are the sunnier ones, as on clear winter days."""
    first = date(2026, 1, 1)
    days = []
    for index in range(count):
        difference = 10.0 + index % 16
        sun = 0.1 + 0.04 * (difference - 10.0) + (index * 3 % 5) * 0.06
        days.append((first + timedelta(days=index), difference, sun, ua * 24 / 1000 * difference + base - area * sun))
    return days


def test_the_sun_no_longer_bends_the_heat_loss_coefficient() -> None:
    days = _sun_days(40)
    plain = fit_heat_loss([(difference, energy) for _, difference, _, energy in days])
    fit = fit_heat_loss_sun([(difference, sun, energy) for _, difference, sun, energy in days])
    assert plain is not None and fit is not None
    # the sunny cold days used less heat: without the sun the house looks better insulated than it is
    assert plain.ua < 141.0
    assert (fit.ua, fit.base_kwh_per_day, fit.sun_area) == (pytest.approx(150.0), pytest.approx(10.0), pytest.approx(6.0))
    assert (fit.days, fit.rejected, fit.r2) == (40, 0, pytest.approx(1.0))


def test_the_fit_with_the_sun_needs_days_that_tell_it_apart() -> None:
    days = [(difference, sun, energy) for _, difference, sun, energy in _sun_days(40)]
    assert fit_heat_loss_sun(days[:13]) is None
    assert fit_heat_loss_sun(days[:14]) is not None
    # every day as sunny as the others
    assert fit_heat_loss_sun([(difference, 0.5, energy) for difference, _, energy in days]) is None
    # a sun that costs heat, or that comes through more window than a house has, is noise
    assert fit_heat_loss_sun([(d, s, e) for _, d, s, e in _sun_days(40, area=-3.0)]) is None
    assert fit_heat_loss_sun([(d, s, e) for _, d, s, e in _sun_days(40, area=60.0, base=80.0)]) is None
    # a negative base load: through the origin, the sun still found
    fit = fit_heat_loss_sun([(d, s, e) for _, d, s, e in _sun_days(40, base=-1.0)])
    assert fit is not None and fit.base_kwh_per_day == 0.0 and fit.sun_area > 0


def test_one_wrongly_booked_day_does_not_bend_the_fit_with_the_sun() -> None:
    days = [(difference, sun, energy) for _, difference, sun, energy in _sun_days(40)]
    difference, sun, energy = days[20]
    days[20] = (difference, sun, energy + 40.0)
    fit = fit_heat_loss_sun(days)
    assert fit is not None and fit.rejected == 1
    assert (fit.ua, fit.sun_area) == (pytest.approx(150.0), pytest.approx(6.0))


def test_the_energy_check_uses_the_sun_only_once_it_predicts_better() -> None:
    sun_days = _sun_days(60)
    days = [(day, difference, energy) for day, difference, _, energy in sun_days]
    check = energy_check(days, sun_days)
    assert check is not None
    sun = check["sun"]
    assert (sun["days"], sun["last_day"], sun["median_abs_error"], sun["better"]) == (30, check["last_day"], 0.0, True)
    assert sun["plain_median_abs_error"] >= 0.3
    # too few days predicted with the sun yet (the first 14 only fit it)
    assert energy_check(days[:30], sun_days[:30])["sun"]["better"] is False
    # a house the sun does not reach: both are exact, the sun is not better
    flat = _sun_days(60, area=0.0)
    flat_check = energy_check([(day, difference, energy) for day, difference, _, energy in flat], flat)
    assert flat_check["sun"]["better"] is False
    # without days with the sun there is nothing to compare
    assert energy_check(days)["sun"] is None and energy_check(days, [])["sun"] is None


def test_the_day_has_the_sun_only_when_it_had_it_all_day() -> None:
    house = HouseLearner()
    start = datetime(2026, 11, 1, 0, 0, tzinfo=TZ)
    step = timedelta(minutes=5)
    for index in range(288 * 2):
        moment = start + index * step
        # the second day has a cloud cover only in the night (its sun would all be 0)
        sun = 100.0 if moment.day == 1 else (0.0 if moment.hour < 7 or moment.hour >= 17 else None)
        house.add_sample(moment, {"indoor": 21.0, "outdoor": 1.0, "sun": sun}, None)
    house.add_sample(start + timedelta(days=2), {"indoor": 21.0, "outdoor": 1.0}, None)
    assert [day.get("sun") for day in house.days] == [100.0, None]
    house.add_meter_days({"2026-11-01": 60.0, "2026-11-02": 55.0})
    # W/m² over the day: kWh/m²
    assert house.heat_loss_sun_days() == [(date(2026, 11, 1), 20.0, pytest.approx(2.4), 60.0)]
    assert len(house.heat_loss_days()) == 2


async def test_the_sunshine_comes_from_the_weather_entity(hass: HomeAssistant, entry, freezer) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_WEATHER: "weather.home"})
    hass.states.async_set("weather.home", "cloudy", {"temperature": 1.0, "cloud_coverage": 60})
    await _setup(hass, entry, freezer, _at(10, 12))
    coordinator = entry.runtime_data
    now = _at(10, 12)
    snapshot = coordinator.snapshot(hass.states.get, now)
    assert snapshot.sun == pytest.approx(irradiance(now, hass.config.latitude, hass.config.longitude, 60.0))
    assert snapshot.sun > 0
    hass.states.async_set("weather.home", "cloudy", {"temperature": 1.0})
    assert coordinator.snapshot(hass.states.get, now).sun is None


async def test_the_heat_loss_coefficient_is_the_one_with_the_sun_once_proven(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    await _setup(hass, entry, freezer, _at(10, 12))
    coordinator = entry.runtime_data
    sun_days = _sun_days(60)
    days = [(day, difference, energy) for day, difference, _, energy in sun_days]
    monkeypatch.setattr(coordinator.learner, "heat_loss_days", lambda lag=0: list(days))
    monkeypatch.setattr(coordinator.learner, "heat_loss_sun_days", lambda lag=0: list(sun_days[:30]))
    await _refresh(hass, entry, freezer, _at(10, 12, 5))
    await _refresh(hass, entry, freezer, _at(10, 12, 10))
    data = coordinator.data
    # 30 days with the sun: shown, not used (16 predicted, and they ended a month ago)
    assert data.heat_loss_sun is not None and data.sun_in_use is False
    assert (data.ua_source, data.ua) == ("learnt", pytest.approx(data.heat_loss.ua))
    attributes = hass.states.get("sensor.degree_dealer_heat_loss_coefficient").attributes
    assert attributes["sun"]["in_use"] is False and attributes["sun"]["sun_area_m2"] == 6.0

    monkeypatch.setattr(coordinator.learner, "heat_loss_sun_days", lambda lag=0: list(sun_days))
    await _refresh(hass, entry, freezer, _at(10, 12, 15))
    await _refresh(hass, entry, freezer, _at(10, 12, 20))
    data = coordinator.data
    assert data.sun_in_use is True
    assert (data.ua_source, data.ua) == ("learnt_sun", pytest.approx(150.0))
    state = hass.states.get("sensor.degree_dealer_heat_loss_coefficient")
    assert float(state.state) == 150.0 and state.attributes["sun"]["in_use"] is True

    # the weather lost its cloud cover more than a week before the newest day: back without the sun
    later = days + [(days[-1][0] + timedelta(days=offset), 12.0, 53.2) for offset in range(1, 10)]
    monkeypatch.setattr(coordinator.learner, "heat_loss_days", lambda lag=0: list(later))
    await _refresh(hass, entry, freezer, _at(10, 12, 25))
    await _refresh(hass, entry, freezer, _at(10, 12, 30))
    assert (coordinator.data.sun_in_use, coordinator.data.ua_source) == (False, "learnt")

    # a value set by hand always wins
    monkeypatch.setattr(coordinator.learner, "heat_loss_days", lambda lag=0: list(days))
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_MANUAL_UA: 200.0})
    await hass.async_block_till_done()
    await _refresh(hass, entry, freezer, _at(10, 12, 35))
    await _refresh(hass, entry, freezer, _at(10, 12, 40))
    assert (entry.runtime_data.data.ua_source, entry.runtime_data.data.ua) == ("manual", 200.0)


async def test_the_dashboard_shows_the_fit_with_the_sun(hass: HomeAssistant) -> None:
    from homeassistant.helpers.template import Template

    from custom_components.degree_dealer import dashboard as dd
    from custom_components.degree_dealer.dashboard import MODEL, load_texts

    texts = load_texts("en")
    model = dd._fill(MODEL, texts, heat_loss="sensor.test_heat_loss", learning="sensor.test_days", tau="sensor.test_tau")
    sun_days = _sun_days(60)
    check = energy_check([(day, difference, energy) for day, difference, _, energy in sun_days], sun_days)
    sun = {"learnt_value": 150.0, "sun_area_m2": 6.0, "in_use": True}
    hass.states.async_set("sensor.test_heat_loss", "150", {"source": "learnt_sun", "energy_check": check, "sun": sun})
    rendered = Template(model, hass).async_render(parse_result=False)
    for expected in (
        "| Source | Learnt from meter data and the sun |",
        "| With the sun | 150.0 W/K, 6.0 m² (in use) |",
        f"| Model check: the sun | ± 0.0 kWh; without the sun ± {check['sun']['plain_median_abs_error']} kWh (30 days) |",
    ):
        assert expected in rendered, rendered
    hass.states.async_set("sensor.test_heat_loss", "150", {"source": "learnt", "energy_check": None, "sun": {**sun, "in_use": False}})
    rendered = Template(model, hass).async_render(parse_result=False)
    assert "| With the sun | 150.0 W/K, 6.0 m² (shadow mode) |" in rendered
    assert "| Model check: the sun | - |" in rendered
    hass.states.async_set("sensor.test_heat_loss", "150", {"source": "learnt", "energy_check": None, "sun": None})
    assert "| With the sun | - |" in Template(model, hass).async_render(parse_result=False)
