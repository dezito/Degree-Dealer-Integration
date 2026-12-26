"""The sun in the heat loss fit: sunshine from a solar sensor or the sun's elevation and the cloud cover."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from homeassistant.core import HomeAssistant

from custom_components.degree_dealer.const import CONF_MANUAL_UA, CONF_OUTDOOR, CONF_SUN, CONF_WEATHER
from custom_components.degree_dealer.coordinator import _sun_proven
from custom_components.degree_dealer.learning import HouseLearner
from custom_components.degree_dealer.model import energy_check, fit_heat_loss, fit_heat_loss_sun
from custom_components.degree_dealer.solar import (
    SENSOR_STUCK,
    WEATHER_STALE,
    clear_sky_irradiance,
    irradiance,
    sensor_sunshine,
    stuck,
    sun_elevation,
)

from .test_night_plan import _at, _refresh, _setup

TZ = ZoneInfo("Europe/Copenhagen")
COPENHAGEN = (55.68, 12.57)
HEAT_LOSS = "sensor.degree_dealer_heat_loss_coefficient"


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
    # Haurwitz at 57.8°, less Kasten and Czeplak's 1 - 0.75 * cloud^3.4
    assert irradiance(noon, *COPENHAGEN, 0.0) == pytest.approx(868.3, abs=0.5)
    assert irradiance(noon, *COPENHAGEN, 50.0) == pytest.approx(806.6, abs=0.5)
    assert irradiance(noon, *COPENHAGEN, 100.0) == pytest.approx(217.1, abs=0.5)
    assert irradiance(datetime(2026, 6, 21, 1, 0, tzinfo=TZ), *COPENHAGEN, 0.0) == 0.0
    assert irradiance(noon, *COPENHAGEN, None) is None
    assert irradiance(noon, *COPENHAGEN, float("nan")) is None
    assert irradiance(noon, *COPENHAGEN, 140.0) == irradiance(noon, *COPENHAGEN, 100.0)


def test_a_solar_sensor_gives_its_sunshine() -> None:
    assert sensor_sunshine(2300.0, "W") == (2300.0, "power")
    assert sensor_sunshine(2.3, "kW") == (2300.0, "power")
    assert sensor_sunshine(410.0, "W/m²") == (410.0, "irradiance")
    assert sensor_sunshine(410.0, "W/m2") == (410.0, "irradiance")
    assert sensor_sunshine(0.41, "kW/m²") == (pytest.approx(410.0), "irradiance")
    assert sensor_sunshine(0.41, "kW/m2") == (pytest.approx(410.0), "irradiance")
    assert sensor_sunshine(0.0023, "MW") == (pytest.approx(2300.0), "power")
    assert sensor_sunshine(float("nan"), "W") == (None, "power")
    # an inverter that counts its own use at night is no sun
    assert sensor_sunshine(-12.0, "W") == (0.0, "power")
    assert sensor_sunshine(None, "W") == (None, "power")
    # a sensor of something else gives no sun
    assert sensor_sunshine(21.0, "°C") == (None, None)
    assert sensor_sunshine(21.0, None) == (None, None)


def _sun_days(count: int, *, ua: float = 150.0, base: float = 10.0, area: float = 6.0) -> list[tuple[date, float, float, float]]:
    """The colder days are the sunnier ones, as on clear winter days."""
    first = date(2026, 1, 1)
    days = []
    for index in range(count):
        difference = 10.0 + index % 16
        sun = 0.1 + 0.04 * (difference - 10.0) + (index * 3 % 5) * 0.1
        days.append((first + timedelta(days=index), difference, sun, ua * 24 / 1000 * difference + base - area * sun))
    return days


def test_the_sun_no_longer_bends_the_heat_loss_coefficient() -> None:
    days = _sun_days(60)
    plain = fit_heat_loss([(difference, energy) for _, difference, _, energy in days])
    fit = fit_heat_loss_sun([(difference, sun, energy) for _, difference, sun, energy in days])
    assert plain is not None and fit is not None
    # the sunny cold days used less heat: without the sun the house looks better insulated than it is
    assert plain.ua == pytest.approx(140.4, abs=0.1)
    assert (fit.ua, fit.base_kwh_per_day, fit.sun_area) == (pytest.approx(150.0), pytest.approx(10.0), pytest.approx(6.0))
    assert (fit.days, fit.rejected, fit.r2) == (60, 0, pytest.approx(1.0))


def test_the_fit_with_the_sun_needs_days_that_tell_it_apart() -> None:
    days = [(difference, sun, energy) for _, difference, sun, energy in _sun_days(40)]
    assert fit_heat_loss_sun(days[:13]) is None
    assert fit_heat_loss_sun(days[:14]) is not None
    # every day as sunny as the others
    assert fit_heat_loss_sun([(difference, 0.5, energy) for difference, _, energy in days]) is None
    # a sun that only follows the cold cannot be told from the heat loss
    assert fit_heat_loss_sun([(d, 0.1 + 0.04 * (d - 10.0), e) for d, _, e in days]) is None
    # a sun that costs heat, or that comes through more window than a house has, is noise
    assert fit_heat_loss_sun([(d, s, e) for _, d, s, e in _sun_days(40, area=-3.0)]) is None
    assert fit_heat_loss_sun([(d, s, e) for _, d, s, e in _sun_days(40, area=60.0, base=80.0)]) is None
    # a negative base load: through the origin, the sun still found
    fit = fit_heat_loss_sun([(d, s, e) for _, d, s, e in _sun_days(40, base=-1.0)])
    assert fit is not None and fit.base_kwh_per_day == 0.0 and fit.sun_area == pytest.approx(5.72, abs=0.01)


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
    assert check["sun"] == {
        "days": 30, "last_day": "2026-03-01", "median_abs_error": 0.0, "mean_abs_error": 0.0,
        "plain_median_abs_error": 0.6, "plain_mean_abs_error": 0.7, "better": True,
    }
    # too few days predicted with the sun yet (the first 14 only fit it)
    assert energy_check(days[:30], sun_days[:30])["sun"]["better"] is False
    # a house the sun does not reach: both are exact, the sun is not better
    flat = _sun_days(60, area=0.0)
    flat_check = energy_check([(day, difference, energy) for day, difference, _, energy in flat], flat)
    assert flat_check["sun"]["better"] is False
    # without days with the sun there is nothing to compare
    assert energy_check(days)["sun"] is None and energy_check(days, [])["sun"] is None


def test_only_a_recent_check_proves_the_sun() -> None:
    sun = {"better": True, "last_day": "2026-03-01"}
    assert _sun_proven({"last_day": "2026-03-08", "sun": sun}) is True
    assert _sun_proven({"last_day": "2026-03-09", "sun": sun}) is False
    assert _sun_proven({"last_day": "2026-03-01", "sun": {**sun, "better": False}}) is False
    assert _sun_proven({"last_day": "2026-03-01", "sun": None}) is False
    assert _sun_proven(None) is False
    # stored by something else
    assert _sun_proven({"last_day": "yesterday", "sun": sun}) is False
    assert _sun_proven({"sun": sun}) is False


def _day(house: HouseLearner, start: datetime, sun_at, source: str | None = "cloud", *, absent=lambda moment: False) -> None:  # type: ignore[no-untyped-def]
    """A day of samples; sun_at(moment) gives (sun, clear-sky W/m²); absent(moment): no sample at all."""
    clear_day = sum(sun_at(start + index * timedelta(minutes=5))[1] for index in range(288))
    for index in range(288):
        moment = start + index * timedelta(minutes=5)
        if absent(moment):
            continue
        sun, clear = sun_at(moment)
        house.add_sample(
            moment,
            {
                "indoor": 21.0,
                "outdoor": 1.0,
                "sun": sun,
                "_clear_have": clear if sun is not None else None,
                "_clear_day": clear_day,
            },
            None,
            source,
        )


def _december(moment: datetime) -> bool:
    return 9 <= moment.hour < 16  # 7 hours of daylight


def _sunny(level: float):  # type: ignore[no-untyped-def]
    return lambda moment: (level if _december(moment) else 0.0, 500.0 if _december(moment) else 0.0)


def _gap(level: float, gone):  # type: ignore[no-untyped-def]
    return lambda moment: (None if gone(moment) else _sunny(level)(moment)[0], _sunny(level)(moment)[1])


def _close(house: HouseLearner, start: datetime, days: int) -> None:
    house.add_sample(start + timedelta(days=days), {"indoor": 21.0, "outdoor": 1.0}, None)


def test_the_day_has_the_sun_only_when_its_samples_hold_its_sunshine() -> None:
    house = HouseLearner()
    start = datetime(2026, 12, 1, 0, 0, tzinfo=TZ)
    # sunny; then a weather entity without a cloud cover for 2 of the 7 hours of daylight (the
    # nights alone would make 204 samples of 0); then for 30 minutes of it: filled in from the rest
    _day(house, start, _sunny(288.0))
    _day(house, start + timedelta(days=1), _gap(100.0, lambda moment: 11 <= moment.hour < 13))
    _day(house, start + timedelta(days=2), _gap(100.0, lambda moment: moment.hour == 11 and moment.minute < 30))
    # Home Assistant down from 08:45 to 16:00 (201 samples, all of them dark), and from 9 to 13
    _day(house, start + timedelta(days=3), _sunny(100.0), absent=lambda moment: (8, 45) <= (moment.hour, moment.minute) < (16, 0))
    _day(house, start + timedelta(days=4), _sunny(100.0), absent=lambda moment: 9 <= moment.hour < 13)
    _close(house, start, 5)
    # 7 hours of 288 W/m²: 84 W/m² over 24 hours
    assert [day.get("sun") for day in house.days] == [84.0, None, pytest.approx(29.167, abs=0.001), None, None]
    assert [day.get("sun_source") for day in house.days] == ["cloud", None, "cloud", None, None]
    assert all(not key.startswith("_") for day in house.days for key in day)
    house.add_meter_days({f"2026-12-0{day}": 60.0 for day in range(1, 6)})
    # W/m² over 24 hours: kWh/m² per day
    assert house.heat_loss_sun_days()[0] == (date(2026, 12, 1), 20.0, pytest.approx(2.016), 60.0)
    assert len(house.heat_loss_sun_days()) == 2 and len(house.heat_loss_days()) == 5


def test_an_inverter_that_wakes_after_sunrise_misses_little_sun() -> None:
    house = HouseLearner()
    start = datetime(2026, 12, 1, 0, 0, tzinfo=TZ)

    def low_sun(moment: datetime) -> tuple[float | None, float]:
        if not _december(moment):
            return 0.0, 0.0
        if moment.hour == 9:
            return None, 50.0  # an hour of low sun: the inverter still asleep
        return 300.0, 500.0

    # 12 of 84 daylight samples without a value, but only 600 of 36600 W/m² of the day's clear sky
    _day(house, start, low_sun, "sensor:sensor.pv_power")
    _close(house, start, 1)
    assert house.days[0]["sun"] == pytest.approx(300.0 * 72 * 36600 / 36000 / 288, abs=0.001)
    assert house.days[0]["sun_source"] == "sensor:sensor.pv_power"


def test_the_sun_of_one_source_is_never_fitted_with_another() -> None:
    house = HouseLearner()
    start = datetime(2026, 12, 1, 0, 0, tzinfo=TZ)
    _day(house, start, _sunny(200.0), "cloud")
    _day(house, start + timedelta(days=1), _sunny(200.0), "sensor:sensor.pv_power")
    # a solar sensor chosen at noon: the day starts its sun again, from the sensor only, and so
    # misses the morning
    third = start + timedelta(days=2)
    clear_day = 500.0 * 84
    for index in range(288):
        moment = third + index * timedelta(minutes=5)
        sun, clear = _sunny(200.0)(moment)
        source = "cloud" if moment.hour < 12 else "sensor:sensor.pv_power"
        house.add_sample(moment, {"indoor": 21.0, "outdoor": 1.0, "sun": sun, "_clear_have": clear, "_clear_day": clear_day}, None, source)
    _close(house, start, 3)
    assert [day.get("sun_source") for day in house.days] == ["cloud", "sensor:sensor.pv_power", None]
    # and a day stored by the version before (no source, judged by an earlier rule) is not used
    house.days.append({"date": "2026-12-04", "samples": 288, "indoor": 21.0, "outdoor": 1.0, "sun": 50.0})
    house.add_meter_days({f"2026-12-0{day}": 60.0 for day in range(1, 5)})
    assert [day for day, *_ in house.heat_loss_sun_days()] == [date(2026, 12, 1)]
    assert [day for day, *_ in house.heat_loss_sun_days(0, "sensor:sensor.pv_power")] == [date(2026, 12, 2)]
    # the day's source survives a restart
    house.sun_source = "sensor:sensor.pv_power"
    assert HouseLearner.from_dict(house.to_dict()).sun_source == "sensor:sensor.pv_power"


def test_a_value_that_stands_still_in_daylight_is_stuck() -> None:
    # Copenhagen, 21 December: the sun's centre is above the horizon from 08:45 to 15:31
    noon = datetime(2026, 12, 21, 12, 0, tzinfo=TZ)
    assert stuck(noon - SENSOR_STUCK, noon, SENSOR_STUCK, *COPENHAGEN)
    assert not stuck(noon - SENSOR_STUCK + timedelta(minutes=1), noon, SENSOR_STUCK, *COPENHAGEN)
    # 0 W kept through the night is stuck only once the sun has been up for the hour
    evening = datetime(2026, 12, 20, 16, 0, tzinfo=TZ)
    assert not stuck(evening, datetime(2026, 12, 21, 9, 30, tzinfo=TZ), SENSOR_STUCK, *COPENHAGEN)
    assert stuck(evening, datetime(2026, 12, 21, 9, 50, tzinfo=TZ), SENSOR_STUCK, *COPENHAGEN)
    # the weather may stand still for longer: three hours of daylight
    assert not stuck(noon - timedelta(hours=2), noon, WEATHER_STALE, *COPENHAGEN)
    assert stuck(datetime(2026, 12, 21, 9, 0, tzinfo=TZ), datetime(2026, 12, 21, 12, 40, tzinfo=TZ), WEATHER_STALE, *COPENHAGEN)
    # the same moment in another time zone is the same
    assert stuck((noon - SENSOR_STUCK).astimezone(ZoneInfo("UTC")), noon, SENSOR_STUCK, *COPENHAGEN)


async def test_a_solar_sensor_that_hangs_is_no_sun(hass: HomeAssistant, entry, freezer) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_SUN: "sensor.pv_power"})
    await _setup(hass, entry, freezer, _at(10, 12))
    coordinator = entry.runtime_data
    attributes = {"unit_of_measurement": "W", "device_class": "power"}
    freezer.move_to(_at(10, 11))
    hass.states.async_set("sensor.pv_power", "640", attributes)
    # unchanged for 59 minutes: still the sun; for an hour: it hangs
    assert coordinator.snapshot(hass.states.get, _at(10, 11, 59)).sun == 640.0
    assert coordinator.snapshot(hass.states.get, _at(10, 12)).sun is None
    # reported again with the same value, or with only an attribute changed, it has still not changed
    freezer.move_to(_at(10, 12))
    hass.states.async_set("sensor.pv_power", "640", attributes)
    assert coordinator.snapshot(hass.states.get, _at(10, 12)).sun is None
    hass.states.async_set("sensor.pv_power", "640", {**attributes, "last_poll": "12:00"})
    assert hass.states.get("sensor.pv_power").last_updated > hass.states.get("sensor.pv_power").last_changed
    assert coordinator.snapshot(hass.states.get, _at(10, 12)).sun is None
    # a new value is the sun again; at night it is 0, stuck or not
    hass.states.async_set("sensor.pv_power", "655", attributes)
    assert coordinator.snapshot(hass.states.get, _at(10, 12, 5)).sun == 655.0
    assert coordinator.snapshot(hass.states.get, _at(10, 23, 30)).sun == 0.0


async def test_a_weather_entity_that_stopped_is_no_sun(hass: HomeAssistant, entry, freezer) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_WEATHER: "weather.home"})
    await _setup(hass, entry, freezer, _at(10, 12))
    coordinator = entry.runtime_data
    freezer.move_to(_at(10, 9))
    hass.states.async_set("weather.home", "cloudy", {"temperature": 1.0, "temperature_unit": "°C", "cloud_coverage": 100})
    expected = irradiance(_at(10, 11, 59), hass.config.latitude, hass.config.longitude, 100.0)
    assert coordinator.snapshot(hass.states.get, _at(10, 11, 59)).sun == pytest.approx(expected)
    assert coordinator.snapshot(hass.states.get, _at(10, 12)).sun is None
    # still overcast, but the weather changed around it: updated, so the sun again
    freezer.move_to(_at(10, 12))
    hass.states.async_set("weather.home", "cloudy", {"temperature": 1.5, "temperature_unit": "°C", "cloud_coverage": 100})
    assert coordinator.snapshot(hass.states.get, _at(10, 12)).sun == pytest.approx(
        irradiance(_at(10, 12), hass.config.latitude, hass.config.longitude, 100.0)
    )


@pytest.mark.parametrize("sensor", [False, True])
async def test_the_outdoor_temperature_of_a_weather_entity_that_stopped_is_not_known(
    hass: HomeAssistant, entry, freezer, sensor: bool
) -> None:
    options = {**entry.options, CONF_WEATHER: "weather.home"}
    if not sensor:
        options[CONF_OUTDOOR] = None
    hass.config_entries.async_update_entry(entry, options=options)
    await _setup(hass, entry, freezer, _at(10, 12))
    coordinator = entry.runtime_data
    freezer.move_to(_at(10, 20))
    hass.states.async_set("weather.home", "cloudy", {"temperature": 3.5, "temperature_unit": "°C", "cloud_coverage": 100})
    outdoor = coordinator.snapshot(hass.states.get, _at(10, 22, 59)).outdoor
    stopped = coordinator.snapshot(hass.states.get, _at(10, 23)).outdoor
    if sensor:
        # the outdoor sensor is read, whatever the weather
        assert outdoor == stopped == float(hass.states.get(entry.options[CONF_OUTDOOR]).state) != 3.5
    else:
        # also at night: three hours without an update and the weather entity has stopped
        assert (outdoor, stopped) == (3.5, None)
        freezer.move_to(_at(10, 23))
        hass.states.async_set("weather.home", "cloudy", {"temperature": 3.5, "temperature_unit": "°C", "cloud_coverage": 99})
        assert coordinator.snapshot(hass.states.get, _at(10, 23)).outdoor == 3.5
        hass.states.async_set("weather.home", "unavailable", {})
        assert coordinator.snapshot(hass.states.get, _at(10, 23)).outdoor is None


async def test_the_outdoor_temperature_of_the_weather_entity_is_in_celsius(hass: HomeAssistant, entry, freezer) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_WEATHER: "weather.home", CONF_OUTDOOR: None})
    await _setup(hass, entry, freezer, _at(10, 12))
    coordinator = entry.runtime_data
    for attributes, expected in (
        ({"temperature": 3.5, "temperature_unit": "°C"}, 3.5),
        # read as °C, 38.3 °F would be a mild day: no heating and a deep setback
        ({"temperature": 38.3, "temperature_unit": "°F"}, 3.5),
        ({"temperature": 276.65, "temperature_unit": "K"}, 3.5),
        # no known unit: no outdoor temperature
        ({"temperature": 3.5}, None),
        ({"temperature": 3.5, "temperature_unit": "°Ré"}, None),
        ({"temperature": 3.5, "temperature_unit": ["°C"]}, None),
        ({"temperature": True, "temperature_unit": "°C"}, None),
        ({"temperature": "unknown", "temperature_unit": "°C"}, None),
    ):
        hass.states.async_set("weather.home", "cloudy", attributes)
        outdoor = coordinator.snapshot(hass.states.get, _at(10, 12)).outdoor
        assert outdoor == (None if expected is None else pytest.approx(expected)), attributes


async def test_the_sunshine_comes_from_the_weather_entity(hass: HomeAssistant, entry, freezer) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_WEATHER: "weather.home"})
    hass.states.async_set("weather.home", "cloudy", {"temperature": 1.0, "temperature_unit": "°C", "cloud_coverage": 60})
    await _setup(hass, entry, freezer, _at(10, 12))
    coordinator = entry.runtime_data
    noon, night = _at(10, 12), _at(10, 23)
    snapshot = coordinator.snapshot(hass.states.get, noon)
    assert (snapshot.sun_source, snapshot.daylight) == ("cloud", True)
    assert snapshot.sun == pytest.approx(irradiance(noon, hass.config.latitude, hass.config.longitude, 60.0)) and snapshot.sun > 0
    hass.states.async_set("weather.home", "cloudy", {"temperature": 1.0, "temperature_unit": "°C"})
    assert coordinator.snapshot(hass.states.get, noon).sun is None
    # at night there is no sun, with or without a cloud cover
    assert (coordinator.snapshot(hass.states.get, night).sun, coordinator.snapshot(hass.states.get, night).daylight) == (0.0, False)


async def test_a_solar_sensor_wins_over_the_cloud_cover(hass: HomeAssistant, entry, freezer) -> None:
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_WEATHER: "weather.home", CONF_SUN: "sensor.pv_power"}
    )
    hass.states.async_set("weather.home", "cloudy", {"temperature": 1.0, "temperature_unit": "°C", "cloud_coverage": 60})
    hass.states.async_set("sensor.pv_power", "1.8", {"unit_of_measurement": "kW", "device_class": "power"})
    await _setup(hass, entry, freezer, _at(10, 12))
    coordinator = entry.runtime_data
    noon, night = _at(10, 12), _at(10, 23)
    snapshot = coordinator.snapshot(hass.states.get, noon)
    assert (snapshot.sun, snapshot.sun_source) == (1800.0, "sensor:sensor.pv_power")
    assert coordinator.data.sun_kind == "power"
    # an inverter that sleeps (it keeps its unit): no value by day is no sun known, at night it is 0
    hass.states.async_set("sensor.pv_power", "unavailable", {"unit_of_measurement": "kW", "device_class": "power"})
    assert coordinator.snapshot(hass.states.get, noon).sun is None
    assert coordinator.snapshot(hass.states.get, night).sun == 0.0
    # a sensor not loaded yet at a start keeps what it measured
    hass.states.async_remove("sensor.pv_power")
    assert coordinator._sun_kind() == "power"


async def test_a_day_of_the_solar_sensor_is_learnt_end_to_end(hass: HomeAssistant, entry, freezer) -> None:
    from homeassistant.util import dt as dt_util

    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_SUN: "sensor.pv_power"})
    await _setup(hass, entry, freezer, _at(10, 12))
    coordinator = entry.runtime_data
    start = dt_util.start_of_local_day(date(2026, 1, 11))
    for gap in (False, True):
        house = HouseLearner()
        for index in range(289):
            moment = start + index * timedelta(minutes=5)
            daylight = sun_elevation(moment, hass.config.latitude, hass.config.longitude) > 0
            # asleep at night; with gap, also for two hours around noon
            awake = daylight and not (gap and 11 <= moment.hour < 13)
            freezer.move_to(moment)
            # 800 W, written differently each time: a value that stands still in daylight hangs
            value = ("800", "800.0")[index % 2]
            hass.states.async_set(
                "sensor.pv_power", value if awake else "unavailable", {"unit_of_measurement": "W", "device_class": "power"}
            )
            coordinator.learn(house, moment, coordinator.snapshot(hass.states.get, moment))
        day = house.days[0]
        if gap:
            assert "sun" not in day
        else:
            assert day["sun_source"] == "sensor:sensor.pv_power"
            # 800 W for the hours of daylight, over 24 hours
            hours = sum(
                sun_elevation(start + i * timedelta(minutes=5), hass.config.latitude, hass.config.longitude) > 0 for i in range(288)
            ) / 12
            assert day["sun"] == pytest.approx(800.0 * hours / 24, abs=0.01)


async def test_the_heat_loss_coefficient_is_the_one_with_the_sun_once_proven(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    await _setup(hass, entry, freezer, _at(10, 12))
    coordinator = entry.runtime_data
    sun_days = _sun_days(60)
    days = [(day, difference, energy) for day, difference, _, energy in sun_days]
    shown = sun_days[:30]
    sources: list[str] = []

    def sun_of(lag: int = 0, source: str = "") -> list:  # type: ignore[type-arg]
        sources.append(source)
        return list(shown)

    monkeypatch.setattr(coordinator.learner, "heat_loss_days", lambda lag=0: list(days))
    monkeypatch.setattr(coordinator.learner, "heat_loss_sun_days", sun_of)
    await _refresh(hass, entry, freezer, _at(10, 12, 5))
    # the days of the source chosen now (no solar sensor: the cloud cover)
    assert set(sources) == {"cloud"}
    data = coordinator.data
    # 30 days with the sun: shown, not used (16 predicted, and they ended a month ago)
    assert data.heat_loss_sun is not None and data.sun_in_use is False
    assert (data.ua_source, data.ua) == ("learnt", pytest.approx(data.heat_loss.ua))
    attributes = hass.states.get(HEAT_LOSS).attributes
    assert attributes["sun"] == {
        "learnt_value": 150.0, "sun_gain": 6.0, "sun_kind": "cloud", "base_load_kwh_per_day": 10.0,
        "days_used": 30, "days_rejected": 0, "r2": 1.0, "in_use": False,
    }

    # the check is worked out before the plan: the update that brings the days uses it
    shown = sun_days
    await _refresh(hass, entry, freezer, _at(10, 12, 10))
    data = coordinator.data
    assert data.sun_in_use is True
    assert (data.ua_source, data.ua) == ("learnt_sun", pytest.approx(150.0))
    state = hass.states.get(HEAT_LOSS)
    assert float(state.state) == 150.0 and state.attributes["sun"]["in_use"] is True

    # a check of other days (another learner, before Learn from history) proves nothing
    learner = HouseLearner.from_dict(coordinator.learner.to_dict())
    other = sun_days[:59] + [(sun_days[59][0], 20.0, 0.5, 70.0)]
    monkeypatch.setattr(learner, "heat_loss_days", lambda lag=0: [(day, difference, energy) for day, difference, _, energy in other])
    monkeypatch.setattr(learner, "heat_loss_sun_days", lambda lag=0, source="cloud": list(other))
    coordinator.learner = learner
    assert coordinator.calculate(_at(10, 12, 12)).sun_in_use is False

    # the weather lost its cloud cover more than a week before the newest day: back without the sun
    coordinator.learner = learner
    later = days + [(days[-1][0] + timedelta(days=offset), 12.0, 53.2) for offset in range(1, 10)]
    monkeypatch.setattr(learner, "heat_loss_days", lambda lag=0: list(later))
    monkeypatch.setattr(learner, "heat_loss_sun_days", lambda lag=0, source="cloud": list(sun_days))
    await _refresh(hass, entry, freezer, _at(10, 12, 25))
    assert (coordinator.data.sun_in_use, coordinator.data.ua_source) == (False, "learnt")

    # a value set by hand always wins
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_MANUAL_UA: 200.0})
    await hass.async_block_till_done()
    await _refresh(hass, entry, freezer, _at(10, 12, 35))
    assert (entry.runtime_data.data.ua_source, entry.runtime_data.data.ua) == ("manual", 200.0)


async def test_learning_from_history_keeps_the_sun_the_recorder_no_longer_has(hass: HomeAssistant, entry, freezer, monkeypatch) -> None:
    await _setup(hass, entry, freezer, _at(10, 12))
    coordinator = entry.runtime_data
    coordinator.learner.days = [
        {"date": "2026-01-04", "samples": 288, "indoor": 21.0, "outdoor": 1.0, "sun": 20.0, "sun_source": "cloud"},
        {"date": "2026-01-05", "samples": 288, "indoor": 21.0, "outdoor": 1.0, "sun": 40.0, "sun_source": "sensor:sensor.pv_power"},
        {"date": "2026-01-06", "samples": 288, "indoor": 21.0, "outdoor": 1.0, "sun": 30.0, "sun_source": "cloud"},
    ]

    async def replay(hass: HomeAssistant, coordinator) -> HouseLearner:  # type: ignore[no-untyped-def]
        # the statistics have no sun; the recorder still had the 6th and its cloud cover
        return HouseLearner(
            days=[
                # replayed from the recorder, its sun judged and missed: its own verdict stays
                {"date": "2026-01-04", "samples": 288, "indoor": 21.0, "outdoor": 1.0},
                {"date": "2026-01-05", "samples": 288, "indoor": 21.5, "outdoor": 1.5, "source": "statistics"},
                {"date": "2026-01-06", "samples": 288, "indoor": 21.0, "outdoor": 1.0, "sun": 35.0, "sun_source": "cloud"},
            ],
            history={"status": "done"},
        )

    monkeypatch.setattr("custom_components.degree_dealer.history.async_learn_from_history", replay)
    await coordinator.async_learn_from_history()
    days = {day["date"]: day for day in coordinator.learner.days}
    assert (days["2026-01-05"]["sun"], days["2026-01-05"]["sun_source"], days["2026-01-05"]["indoor"]) == (
        40.0, "sensor:sensor.pv_power", 21.5
    )
    assert (days["2026-01-06"]["sun"], days["2026-01-06"]["sun_source"]) == (35.0, "cloud")
    assert "sun" not in days["2026-01-04"]


async def test_the_dashboard_shows_the_fit_with_the_sun(hass: HomeAssistant) -> None:
    from homeassistant.helpers.template import Template

    from custom_components.degree_dealer import dashboard as dd
    from custom_components.degree_dealer.dashboard import MODEL, load_texts

    texts = load_texts("en")
    model = dd._fill(MODEL, texts, heat_loss="sensor.test_heat_loss", learning="sensor.test_days", tau="sensor.test_tau")
    sun_days = _sun_days(60)
    check = energy_check([(day, difference, energy) for day, difference, _, energy in sun_days], sun_days)
    sun = {"learnt_value": 150.0, "sun_gain": 6.0, "sun_kind": "cloud", "days_used": 60, "in_use": True}
    hass.states.async_set("sensor.test_heat_loss", "150", {"source": "learnt_sun", "energy_check": check, "sun": sun})
    rendered = Template(model, hass).async_render(parse_result=False)
    for expected in (
        "| Source | Learnt from meter data and the sun |",
        "| With the sun | 150.0 W/K, 6.0 m², 60 days (in use) |",
        "| Model check: the sun | ± 0.0 kWh; without the sun ± 0.6 kWh (30 days) |",
    ):
        assert expected in rendered, rendered
    power = {**sun, "sun_kind": "power", "sun_gain": 0.8, "in_use": False}
    hass.states.async_set("sensor.test_heat_loss", "150", {"source": "learnt", "energy_check": None, "sun": power})
    rendered = Template(model, hass).async_render(parse_result=False)
    assert "| With the sun | 150.0 W/K, 0.8 kWh per kWh of solar power, 60 days (shadow mode) |" in rendered
    assert "| Model check: the sun | - |" in rendered
    hass.states.async_set("sensor.test_heat_loss", "150", {"source": "learnt", "energy_check": None, "sun": None})
    assert "| With the sun | - |" in Template(model, hass).async_render(parse_result=False)
